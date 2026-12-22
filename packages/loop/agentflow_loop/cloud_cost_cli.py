"""Cloud cost, the commands: record, from-g0, import-backfill, rollup and to-ledger, run as
`python -m agentflow_loop.cloud_cost ...` or `agentflow cloud-cost ...` (docs/CLOUD_COST.md)."""

from __future__ import annotations

import argparse
import csv
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from agentflow_loop import cloud_cost as cc
from agentflow_loop.cloud_cost import (
    DEFAULT_PRICES,
    DEFAULT_RUNS,
    OUTCOMES,
    PROVISIONINGS,
    SOURCES,
    CostError,
    _check_out,
    append_records,
    day_bounds,
    load_prices,
    make_record,
    parse_time,
    price_age_warning,
    read_records,
    record_from_g0,
    to_ledger,
    write_records,
)
from agentflow_loop.cloud_cost_backfill import (
    gh_merged_prs,
    import_backfill,
    merged_from_csv,
    write_merged_csv,
)
from agentflow_loop.cloud_cost_rollup import (
    HEADER,
    _money,
    idle_by_default,
    parse_windows,
    render,
    render_idle_by_default,
    rollup,
)

# ---- the command line ---------------------------------------------------------------------

def _since(value: str) -> datetime:
    dt = parse_time(value)
    if dt is None:
        raise argparse.ArgumentTypeError(f"not an ISO time: {value!r}")
    return dt


def _ledger_args(p) -> None:
    p.add_argument("--ledger-state-dir", type=Path, default=None,
                   help="also write the run into the usage ledger under this state dir "
                        "(usage/rows.jsonl and usage/moments.jsonl)")
    p.add_argument("--install", default="", help="install name for the ledger rows")


def add_arguments(p: argparse.ArgumentParser) -> None:
    """The options and subcommands, shared by `python -m` and `agentflow cloud-cost`. The
    subcommand lands in `args.action` (`agentflow` keeps `args.cmd` for the verb)."""
    p.add_argument("--prices", type=Path, default=DEFAULT_PRICES)
    sub = p.add_subparsers(dest="action", required=True)

    r = sub.add_parser("record", help="append one run record")
    r.add_argument("--out", type=Path, default=DEFAULT_RUNS)
    r.add_argument("--run-id", required=True)
    r.add_argument("--source", choices=SOURCES, required=True)
    r.add_argument("--repo", default="")
    r.add_argument("--project", default="")
    r.add_argument("--pr", default=None)
    r.add_argument("--commit", default=None)
    r.add_argument("--started", default=None, help="ISO time (no zone = UTC)")
    r.add_argument("--finished", default=None)
    r.add_argument("--day", default=None, help="local date, when no time is known")
    r.add_argument("--machine-type", default=None)
    r.add_argument("--provisioning", choices=PROVISIONINGS, default=None)
    r.add_argument("--billed-minutes", default=None)
    r.add_argument("--wall-minutes", default=None)
    r.add_argument("--outcome", choices=OUTCOMES, default="unknown")
    r.add_argument("--tests-passed", default=None)
    r.add_argument("--tests-failed", default=None)
    r.add_argument("--agent", default="")
    r.add_argument("--note", default="")
    r.add_argument("--cost-basis", default="unknown")
    _ledger_args(r)

    g = sub.add_parser("from-g0", help="append the record of a collected G0 run folder")
    g.add_argument("run_dir", type=Path)
    g.add_argument("--out", type=Path, default=DEFAULT_RUNS)
    g.add_argument("--repo", default="")
    g.add_argument("--project", default="")
    g.add_argument("--pr", default=None)
    g.add_argument("--cost-basis", default="unknown")
    _ledger_args(g)

    i = sub.add_parser("import-backfill", help="convert the backfill CSV into records")
    i.add_argument("csv", type=Path)
    i.add_argument("--out", type=Path, default=DEFAULT_RUNS.with_name("backfill.jsonl"),
                   help="records file to (over)write")
    i.add_argument("--vm-provisioning", choices=("on_demand", "spot"), required=True,
                   help="how the verify VM was provisioned (an explicit assumption)")
    i.add_argument("--vm-on-since", type=_since, default=None,
                   help="when the VM was switched on; a VM run before it is warned about")
    i.add_argument("--repo-hint", action="append", default=[],
                   help="a repo name to look for in free-text cells when no repo= is given")
    i.add_argument("--cost-basis", default="unknown")

    u = sub.add_parser("rollup", help="the daily rollup of a records file")
    u.add_argument("runs", type=Path, nargs="?", default=DEFAULT_RUNS)
    u.add_argument("--vm-on", action="append", default=[], metavar="START[..END]",
                   help="a window when the always-on VM was on (repeatable; ISO, no zone = "
                        "UTC; no END = still on)")
    u.add_argument("--vm-machine", default="e2-standard-8")
    u.add_argument("--vm-provisioning", choices=("on_demand", "spot"), default="on_demand")
    u.add_argument("--vm-disk-gb", type=float, default=100.0,
                   help="the VM's pd-balanced disk size, counted from the first --vm-on start "
                        "(default 100; 0 = disk not counted)")
    u.add_argument("--through", type=_since, default=None, help="count VM hours up to here "
                   "(default: now)")
    u.add_argument("--merged-prs", type=Path, default=None,
                   help="CSV of merged PRs (merged_at or day; repo, pr optional)")
    u.add_argument("--gh-repo", action="append", default=[], metavar="OWNER/REPO",
                   help="count merged PRs of this repo with gh api (repeatable)")
    u.add_argument("--merged-prs-out", type=Path, default=None,
                   help="write the merged PRs read with --gh-repo to this CSV")
    u.add_argument("--note", action="append", default=[],
                   help="a line to print under the header (repeatable), e.g. an assumption")
    u.add_argument("--json", action="store_true")
    u.add_argument("--out", type=Path, default=None,
                   help="also write the text table here")
    u.add_argument("--json-out", type=Path, default=None, help="also write the JSON here")
    u.add_argument("--idle-by-default", action="store_true",
                   help="add a projection: the VM on only for runs plus --idle-minutes, at "
                        "--idle-provisioning prices, plus its boot disk, over --idle-days")
    u.add_argument("--idle-days", type=int, default=3)
    u.add_argument("--idle-minutes", type=float, default=20.0)
    u.add_argument("--idle-provisioning", choices=("on_demand", "spot"), default="spot")
    u.add_argument("--idle-disk-gb", type=float, default=100.0)

    t = sub.add_parser("to-ledger", help="write a records file into the usage ledger")
    t.add_argument("runs", type=Path, nargs="?", default=DEFAULT_RUNS)
    t.add_argument("--state-dir", type=Path, required=True,
                   help="the ledger's state dir (rows go to usage/rows.jsonl)")
    t.add_argument("--install", default="", help="install name for rows that name none")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m agentflow_loop.cloud_cost",
                                description=cc.__doc__.splitlines()[0])
    add_arguments(p)
    return p


def _ledger_line(out: dict) -> str:
    r, m = out["rows"], out["moments"]
    return (f"LEDGER rows appended={r['appended']} unchanged={r['unchanged']} "
            f"refused={r['refused']}; test_run moments appended={m['appended']} "
            f"unchanged={m['unchanged']}")


def main(argv: list[str] | None = None, *, gh_runner=None, now: datetime | None = None) -> int:
    return run(build_parser().parse_args(argv), gh_runner=gh_runner, now=now)


def run(a: argparse.Namespace, *, gh_runner=None, now: datetime | None = None) -> int:
    try:
        prices = load_prices(a.prices)
        today = (now or datetime.now(UTC)).date()
        warn = price_age_warning(prices, today)
        if warn:
            print(f"WARN {warn}", file=sys.stderr)
        if a.action == "record":
            rec = make_record(
                run_id=a.run_id, source=a.source, repo=a.repo, project=a.project, pr=a.pr,
                commit=a.commit, started=a.started, finished=a.finished, day=a.day,
                machine_type=a.machine_type, provisioning=a.provisioning,
                billed_minutes=a.billed_minutes, wall_minutes=a.wall_minutes,
                outcome=a.outcome, tests_passed=a.tests_passed, tests_failed=a.tests_failed,
                prices=prices, agent=a.agent, note=a.note, cost_basis=a.cost_basis)
            append_records(a.out, [rec])
            print(f"RECORDED {rec['run_id']} {rec['day']} {rec['source']} "
                  f"wall={rec['wall_minutes']} usd={_money(rec['usd_est'])} -> {a.out}")
            if a.ledger_state_dir:
                print(_ledger_line(to_ledger([rec], a.ledger_state_dir, a.install)))
            return 0
        if a.action == "from-g0":
            cost = json.loads((a.run_dir / "cost.json").read_text(encoding="utf-8"))
            try:
                summary = json.loads((a.run_dir / "summary.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                summary = None
            rec = record_from_g0(cost, summary, prices, repo=a.repo, project=a.project,
                                 pr=a.pr, cost_basis=a.cost_basis)
            append_records(a.out, [rec])
            print(f"RECORDED {rec['run_id']} {rec['day']} cloud_build "
                  f"billed={rec['billed_minutes']} usd={_money(rec['usd_est'])} -> {a.out}")
            if a.ledger_state_dir:
                print(_ledger_line(to_ledger([rec], a.ledger_state_dir, a.install)))
            return 0
        if a.action == "import-backfill":
            with a.csv.expanduser().open(encoding="utf-8", newline="") as fh:
                rows = list(csv.DictReader(fh))
            records, skipped, warnings = import_backfill(
                rows, prices, vm_provisioning=a.vm_provisioning, vm_on_since=a.vm_on_since,
                repo_hints=a.repo_hint, cost_basis=a.cost_basis)
            write_records(a.out, records)
            for line in skipped:
                print(f"SKIP {line}")
            for line in warnings:
                print(f"WARN {line}")
            print(f"IMPORTED {len(records)} of {len(rows)} rows -> {a.out}")
            return 0
        if a.action == "to-ledger":
            records = read_records(a.runs)
            if not records:
                print(f"ERROR no records in {a.runs}", file=sys.stderr)
                return 2
            out = to_ledger(records, a.state_dir, a.install)
            print(_ledger_line(out))
            failed = out["rows"]["failed"] + out["moments"]["failed"]
            return 1 if failed else 0
        # rollup
        records = read_records(a.runs)
        if not records:
            print(f"ERROR no records in {a.runs}", file=sys.stderr)
            return 2
        through = a.through or now or datetime.now(UTC)
        merged = merged_from_csv(a.merged_prs) if a.merged_prs else []
        if a.gh_repo:
            first = min(r["day"] for r in records)
            gh_warn: list = []
            merged += gh_merged_prs(a.gh_repo, day_bounds(first)[0], through, gh_runner,
                                    gh_warn)
            for line in gh_warn:
                print(f"WARN {line}", file=sys.stderr)
            if a.merged_prs_out:
                write_merged_csv(a.merged_prs_out, merged)
        result = rollup(records, prices, windows=parse_windows(a.vm_on),
                        vm_machine=a.vm_machine, vm_provisioning=a.vm_provisioning,
                        disk_gb=a.vm_disk_gb, through=through, merged=merged)
        result["notes"] = list(a.note)
        text = render(result, a.note)
        if a.idle_by_default:
            result["idle_by_default"] = idle_by_default(
                records, prices, through=through, days=a.idle_days,
                idle_minutes=a.idle_minutes, vm_machine=a.vm_machine,
                vm_provisioning=a.idle_provisioning, disk_gb=a.idle_disk_gb)
            text += "\n" + render_idle_by_default(result["idle_by_default"])
        doc = json.dumps({"header": HEADER, **result}, indent=2)
        print(doc if a.json else text)
        for path, body in ((a.out, text), (a.json_out, doc)):
            if path:
                path = _check_out(path)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(body + "\n", encoding="utf-8")
        return 0
    except (CostError, OSError, ValueError, KeyError) as exc:
        print(f"ERROR cloud_cost: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
