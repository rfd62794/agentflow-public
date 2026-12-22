"""Cloud cost: one record per Google Cloud test run, priced from list prices, rolled up per day.

How much work the cloud test runners did and what it cost, from the runs themselves (no
billing export, no Google credentials). Five commands, all writing outside the repo (the
same commands run as `agentflow cloud-cost ...`):

    uv run python -m agentflow_loop.cloud_cost record --run-id ID --source vm \\
        --repo AgentFlow --pr 123 --started 2026-12-12T18:00Z --finished 2026-12-12T18:11Z \\
        --machine-type e2-standard-8 --provisioning on_demand --outcome pass --tests-passed 15000
    uv run python -m agentflow_loop.cloud_cost from-g0 ~/.agentflow/g0/<run_id> --repo AgentFlow
    uv run python -m agentflow_loop.cloud_cost import-backfill runs.csv --out runs.jsonl \\
        --vm-provisioning on_demand --vm-on-since 2026-12-07T00:30Z
    uv run python -m agentflow_loop.cloud_cost rollup runs.jsonl --vm-on 2026-12-07T00:30Z \\
        --vm-disk-gb 100 --merged-prs merged.csv [--idle-by-default] [--json]
    uv run python -m agentflow_loop.cloud_cost to-ledger runs.jsonl --state-dir DIR --install NAME

Records go to ~/.agentflow/cloud-cost/runs.jsonl by default (one JSON object a line; a later
line with the same run_id replaces an earlier one). A path inside this checkout is refused.

**The record.** `run_id, source (cloud_build|vm), project, pr, repo, commit, started_at,
finished_at, day, machine_type, provisioning (on_demand|spot|cloud_build), billed_minutes,
wall_minutes, outcome (pass|fail|no_tests|error|unknown), tests_passed, tests_failed,
usd_est, price_basis` plus `agent`, `note` and `evidence`. Times are UTC ISO; `day` is the
run's local date (US Eastern by default) from its start, else its finish, else as given.
A VM run's billed_minutes are its wall minutes (a VM bills by uptime, not per run); a Cloud
Build run's are whole minutes, rounded up, as Cloud Build bills them. usd_est is null, never
0, when no price or no minutes are known; price_basis then says why.

**The usage ledger** (docs/USAGE_LEDGER.md, `agentflow_budget.usage_ledger`). Each record
carries the ledger's row fields, in the merged format `usage_ledger.normalize_row` keeps:

    row_id     = "gcp-run:" + run_id         ts        = finished_at, else started_at,
    provider   = "gcp"                                    else local midnight of `day`
    model      = machine_type               minutes   = billed_minutes
    lane       = source (cloud_build | vm)  cost_usd  = usd_est
    job        = repo                       cost_basis= --cost-basis (default "unknown")
    ref        = "PR-<pr>" when known       quality   = "estimated" (list prices)
    measure    = "delta"                    calls     = 1
    source     = cloud_build | vm           agent     = who ran it, when known

`to-ledger` (or `--ledger-state-dir` on record and from-g0) writes those rows into the
ledger proper, `<state_dir>/usage/rows.jsonl`, through `usage_ledger_io.record`, plus one
`test_run` moment per run (moment_id `test_run:gcp-run:<run_id>`) in moments.jsonl, so
`agentflow usage rollup --by lane,job` and the cost-per-work report see the cloud runs.
Writing the same run again appends a new row only when its figures moved (the ledger reads
the newest copy) and adds no second moment; a lower cost with the same (or an earlier) ts is
not written, because the ledger keeps the larger row of a delta bucket that shrank, so the
old row stands. The records file
stays the detail store the daily rollup reads (outcome, wall minutes, tests).

**Daily rollup.** Per local day: runs, wall and billed minutes, the busy cost (the sum of the
runs' own usd_est) and the billed cost: Cloud Build minutes plus, for a VM that stays on,
every hour it was on (hourly list price), whether or not a run was going, and its disk
(pd-balanced per GB-month, prorated by hour) for every hour from the first --vm-on start,
since a disk bills while the VM is stopped. Idle = billed - busy, so an always-on VM's idle hours
show. Each VM run's attributed cost is its own cost plus an equal share of that day's idle
VM cost. Cost per run and per merged PR use the billed cost. Merged PRs come from a CSV
(`merged_at` or `day` column) or, with `--gh-repo`, from `gh api` (never in tests).

Prices come from infra/mini-harness/prices.json (`e2_standard_8_on_demand_hour`,
`e2_standard_8_spot_hour`, `spot_e2_standard_4_hour`, `cloud_build_minute`,
`pd_balanced_gb_month`). These are list-price estimates, not the billing export.
Modules: this one (records, prices, the ledger mapping, G0), cloud_cost_backfill (the
backfill CSV and merged PRs), cloud_cost_rollup (the daily rollup, the idle-by-default
projection and the text table) and cloud_cost_cli (the commands). Stdlib only (plus the `gh`
CLI for `--gh-repo` and agentflow_loop.usage_ledger_io for `to-ledger`).
"""


from __future__ import annotations

import json
import math
from datetime import UTC, date, datetime, timedelta, tzinfo
from pathlib import Path

from agentflow_loop.cost_per_work import ET

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_PRICES = REPO_ROOT / "infra" / "mini-harness" / "prices.json"
DEFAULT_RUNS = Path.home() / ".agentflow" / "cloud-cost" / "runs.jsonl"

SOURCES = ("cloud_build", "vm")
PROVISIONINGS = ("on_demand", "spot", "cloud_build")
OUTCOMES = ("pass", "fail", "no_tests", "error", "unknown")
FIELDS = ("run_id", "source", "project", "pr", "repo", "commit", "started_at", "finished_at",
          "day", "machine_type", "provisioning", "billed_minutes", "wall_minutes", "outcome",
          "tests_passed", "tests_failed", "usd_est", "price_basis", "agent", "note", "evidence")
LEDGER_FIELDS = ("row_id", "ts", "provider", "model", "lane", "job", "ref", "minutes",
                 "cost_usd", "cost_basis", "quality", "measure", "calls")
# The ledger fields a usage row keeps from a record, beyond LEDGER_FIELDS: `source` (the
# ledger's "which writer made it": cloud_build or vm) and `agent`.
LEDGER_ROW_FIELDS = LEDGER_FIELDS + ("source", "agent")

# (machine, provisioning) -> the prices.json key of its hourly list price.
VM_HOURLY = {("e2-standard-8", "on_demand"): "e2_standard_8_on_demand_hour",
             ("e2-standard-8", "spot"): "e2_standard_8_spot_hour",
             ("e2-standard-4", "spot"): "spot_e2_standard_4_hour"}
# Cloud Build machine -> the prices.json key of its per-minute price.
BUILD_MINUTE = {"e2-standard-2": "cloud_build_minute"}
CLOUD_BUILD_DEFAULT_MACHINE = "e2-standard-2"

class CostError(Exception):
    pass


# ---- times --------------------------------------------------------------------------------

def parse_time(value, tz: tzinfo = UTC) -> datetime | None:
    """An aware UTC datetime from ISO text (a trailing Z allowed; no zone = `tz`), or None."""
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value or "").strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(UTC)


def _iso(dt: datetime | None) -> str | None:
    return dt.astimezone(UTC).isoformat(timespec="seconds") if dt else None


def local_day(dt: datetime, tz: tzinfo = ET) -> str:
    return dt.astimezone(tz).date().isoformat()


def day_bounds(day: str, tz: tzinfo = ET) -> tuple[datetime, datetime]:
    """[start, end) of a local calendar day, in UTC (23 or 25 hours on a DST change)."""
    d = date.fromisoformat(day)
    start = datetime(d.year, d.month, d.day, tzinfo=tz)
    nxt = d + timedelta(days=1)
    end = datetime(nxt.year, nxt.month, nxt.day, tzinfo=tz)
    return start.astimezone(UTC), end.astimezone(UTC)


# ---- prices -------------------------------------------------------------------------------

def load_prices(path: Path = DEFAULT_PRICES) -> dict:
    prices = json.loads(Path(path).read_text(encoding="utf-8"))
    for key in ("as_of", "cloud_build_minute", "pd_balanced_gb_month", "hours_per_month"):
        if key not in prices:
            raise CostError(f"{path}: no {key}")
    return prices


def price_age_warning(prices: dict, today: date) -> str:
    """A warning line when the table is past its max age (a rollup of old runs still runs)."""
    try:
        age = (today - date.fromisoformat(prices["as_of"])).days
    except (KeyError, ValueError):
        return "price table has no readable as_of date"
    if age > int(prices.get("max_age_days") or 90):
        return f"price table is {age} days old (as of {prices['as_of']}); check prices.json"
    return ""


def vm_hourly(prices: dict, machine: str | None, provisioning: str | None
              ) -> tuple[float | None, str]:
    """(hourly list price, prices.json key) or (None, why not)."""
    key = VM_HOURLY.get(((machine or "").lower(), provisioning or ""))
    if key is None or key not in prices:
        return None, f"no list price for {machine or 'an unstated machine'} {provisioning}"
    return float(prices[key]), key


def price_run(rec: dict, prices: dict) -> tuple[float | None, str]:
    """(usd_est, price_basis) for one record. Never 0 for an unknown: None and the reason."""
    as_of = prices.get("as_of", "?")
    if rec["source"] == "cloud_build":
        machine = rec.get("machine_type") or CLOUD_BUILD_DEFAULT_MACHINE
        key = BUILD_MINUTE.get(machine.lower())
        assumed = "" if rec.get("machine_type") else \
            f"; machine not stated, Cloud Build default {CLOUD_BUILD_DEFAULT_MACHINE} assumed"
        if key is None or key not in prices:
            return None, f"unpriced: no build-minute price for {machine}"
        if rec.get("billed_minutes") is None:
            return None, f"unpriced: no billed minutes ({key}={prices[key]}{assumed})"
        usd = rec["billed_minutes"] * float(prices[key])
        return round(usd, 6), f"{key}={prices[key]} prices.json as_of {as_of}{assumed}"
    hourly, key = vm_hourly(prices, rec.get("machine_type"), rec.get("provisioning"))
    if hourly is None:
        return None, f"unpriced: {key}"
    if rec.get("wall_minutes") is None:
        return None, f"unpriced: no wall minutes ({key}={hourly})"
    return (round(rec["wall_minutes"] / 60 * hourly, 6),
            f"{key}={hourly} x wall minutes, prices.json as_of {as_of}")


# ---- records ------------------------------------------------------------------------------

def _num(value, what: str, integer: bool = False):
    if value is None or value == "":
        return None
    try:
        n = float(value)
    except (TypeError, ValueError):
        raise CostError(f"{what} must be a number, got {value!r}") from None
    if not math.isfinite(n) or n < 0:
        raise CostError(f"{what} must be a finite number of at least 0, got {value!r}")
    return int(n) if integer else n


def make_record(*, run_id: str, source: str, repo: str = "", project: str = "",
                pr=None, commit: str | None = None, started=None, finished=None,
                day: str | None = None, machine_type: str | None = None,
                provisioning: str | None = None, billed_minutes=None, wall_minutes=None,
                outcome: str = "unknown", tests_passed=None, tests_failed=None,
                prices: dict, usd_est=None, price_basis: str = "", agent: str = "",
                note: str = "", evidence: str = "", cost_basis: str = "unknown",
                tz: tzinfo = ET) -> dict:
    """One run record, priced, with the usage-ledger row fields beside it."""
    run_id = str(run_id or "").strip()
    if not run_id:
        raise CostError("a run needs a run_id")
    if source not in SOURCES:
        raise CostError(f"source must be one of {', '.join(SOURCES)}, got {source!r}")
    if source == "cloud_build":
        provisioning = "cloud_build"
    elif provisioning not in ("on_demand", "spot"):
        raise CostError(f"a VM run's provisioning must be on_demand or spot, got {provisioning!r}")
    if outcome not in OUTCOMES:
        raise CostError(f"outcome must be one of {', '.join(OUTCOMES)}, got {outcome!r}")
    start, finish = parse_time(started), parse_time(finished)
    if start and finish and finish < start:
        raise CostError(f"{run_id}: finishes before it starts")
    wall = _num(wall_minutes, "wall_minutes")
    if wall is None and start and finish:
        wall = round((finish - start).total_seconds() / 60, 2)
    billed = _num(billed_minutes, "billed_minutes")
    if billed is None and wall is not None:
        billed = wall if source == "vm" else float(math.ceil(wall - 1e-9))
    when = start or finish
    if when:
        day = local_day(when, tz)
    elif day:
        day = date.fromisoformat(day).isoformat()
    else:
        raise CostError(f"{run_id}: no start, finish or day")
    pr = _num(pr, "pr", integer=True)
    rec = {"run_id": run_id, "source": source, "project": project or "", "pr": pr,
           "repo": repo or "", "commit": commit or None, "started_at": _iso(start),
           "finished_at": _iso(finish), "day": day,
           "machine_type": (machine_type or "").lower() or None, "provisioning": provisioning,
           "billed_minutes": billed, "wall_minutes": wall, "outcome": outcome,
           "tests_passed": _num(tests_passed, "tests_passed", integer=True),
           "tests_failed": _num(tests_failed, "tests_failed", integer=True),
           "agent": agent or "", "note": note or "", "evidence": evidence or ""}
    usd, basis = price_run(rec, prices)
    if usd is None and usd_est not in (None, ""):
        usd, basis = round(float(usd_est), 6), "as recorded by the source (no list price here)"
    rec["usd_est"], rec["price_basis"] = usd, price_basis or basis
    ts = finish or start or day_bounds(day, tz)[0]
    rec.update({"row_id": f"gcp-run:{run_id}", "ts": _iso(ts), "provider": "gcp",
                "model": rec["machine_type"] or "", "lane": source, "job": rec["repo"],
                "ref": f"PR-{pr}" if pr is not None else "", "minutes": billed,
                "cost_usd": usd, "cost_basis": cost_basis or "unknown",
                "quality": "estimated", "measure": "delta", "calls": 1})
    return {k: rec[k] for k in FIELDS + LEDGER_FIELDS}


def inside_repo(path: Path) -> bool:
    try:
        Path(path).expanduser().resolve().relative_to(REPO_ROOT)
    except ValueError:
        return False
    return (REPO_ROOT / ".git").exists()


def _check_out(path: Path) -> Path:
    path = Path(path).expanduser()
    if inside_repo(path):
        raise CostError(f"{path} is inside the checkout; runtime records stay outside the repo")
    return path


def read_records(path: Path) -> list[dict]:
    """Records from a JSONL file, the last line per run_id winning; bad lines skipped."""
    best: dict[str, dict] = {}
    try:
        lines = Path(path).expanduser().read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and rec.get("run_id") and rec.get("day") \
                and rec.get("source") in SOURCES:
            best.pop(rec["run_id"], None)
            best[rec["run_id"]] = rec
    return list(best.values())


def append_records(path: Path, records: list[dict]) -> None:
    path = _check_out(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, sort_keys=False) + "\n")


def write_records(path: Path, records: list[dict]) -> None:
    path = _check_out(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


# ---- the usage ledger (docs/USAGE_LEDGER.md) ----------------------------------------------

def ledger_row(rec: dict) -> dict:
    """The usage-ledger row of a record: its LEDGER_ROW_FIELDS, as `agentflow usage record`
    takes them."""
    return {k: rec.get(k) for k in LEDGER_ROW_FIELDS}


def ledger_moment(rec: dict) -> dict:
    """A `test_run` moment for a record, with a stable id so writing it again is a no-op."""
    tests = ""
    if rec.get("tests_passed") is not None or rec.get("tests_failed") is not None:
        tests = f" passed={rec.get('tests_passed') or 0} failed={rec.get('tests_failed') or 0}"
    minutes = rec.get("wall_minutes") if rec.get("wall_minutes") is not None \
        else rec.get("billed_minutes")
    note = (f"{rec['source']} {rec.get('machine_type') or '?'} {rec.get('provisioning')} "
            f"outcome={rec.get('outcome')}{tests}"
            + (f" minutes={minutes:g}" if minutes is not None else ""))
    return {"ts": rec["ts"], "kind": "test_run", "actor": rec.get("agent") or "",
            "lane": rec["source"], "job": rec.get("repo") or "", "ref": rec.get("ref") or "",
            "note": note, "moment_id": f"test_run:{rec['row_id']}"}


def to_ledger(records: list[dict], state_dir, install: str = "", secrets_file=None) -> dict:
    """Write each record's row and test_run moment into the usage ledger under
    `state_dir` (usage/rows.jsonl, usage/moments.jsonl). Returns the ledger's counts."""
    from agentflow_loop import usage_ledger_io as io
    state_dir = _check_out(Path(state_dir))
    rows = io.record(state_dir, [ledger_row(r) for r in records], secrets_file,
                     install=install)
    moments = io.record_moments(state_dir, [ledger_moment(r) for r in records],
                                secrets_file, install=install)
    return {"rows": rows, "moments": moments}


# ---- a G0 run folder (infra/harness/g0/collect.py writes cost.json and summary.json) -----

def record_from_g0(cost: dict, summary: dict | None, prices: dict, *, repo: str = "",
                   project: str = "", pr=None, cost_basis: str = "unknown") -> dict:
    """One record for a collected G0 run: its builds' minutes as collect.py's cost() billed
    them (whole minutes per build), its span from the first start to the last finish, and
    its outcome from summary.json."""
    builds = cost.get("builds") or []
    starts = [parse_time(b.get("start")) for b in builds]
    finishes = [parse_time(b.get("finish")) for b in builds]
    starts, finishes = [s for s in starts if s], [f for f in finishes if f]
    billed = [b.get("billed_min") for b in builds]
    machines = {str(b.get("machine") or "").lower() for b in builds} - {""}
    s = summary or {}
    if not summary:
        outcome = "unknown"
    elif not s.get("units"):
        outcome = "no_tests"
    elif any(s.get(k) for k in ("fail", "timeout", "error")):
        outcome = "fail"
    elif s.get("records_green", s.get("green")):
        outcome = "pass"
    else:
        outcome = "error"
    rec = make_record(
        run_id=str(cost.get("run_id") or s.get("run_id") or ""), source="cloud_build",
        repo=repo, project=project, pr=pr, commit=cost.get("sha") or s.get("sha") or None,
        started=min(starts) if starts else None, finished=max(finishes) if finishes else None,
        machine_type=machines.pop() if len(machines) == 1 else None,
        billed_minutes=sum(billed) if billed and None not in billed else None,
        outcome=outcome, tests_passed=s.get("pass"),
        tests_failed=(sum(int(s.get(k) or 0) for k in ("fail", "timeout", "error"))
                      if summary else None),
        prices=prices, usd_est=cost.get("usd_est"), cost_basis=cost_basis,
        note=f"{len(builds)} build(s) from cost.json")
    return rec


# ---- the command line (agentflow_loop.cloud_cost_cli) --------------------------------------

def main(argv: list[str] | None = None, **kw) -> int:
    """`python -m agentflow_loop.cloud_cost ...`: the commands live in cloud_cost_cli."""
    from agentflow_loop import cloud_cost_cli
    return cloud_cost_cli.main(argv, **kw)


if __name__ == "__main__":
    import sys
    sys.exit(main())
