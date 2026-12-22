"""Staged per-unit test runs: one small unit at a time, one durable row per unit.

Phase 0 is serial on purpose. `pytest-files` collects one unit per test file;
`command` proves the same record shape for one fixed command. Unit rows live in
the install state dir; only the owner-approved slow-test ledger is written in
the repo under test.
"""

from __future__ import annotations

import csv
import fnmatch
import json
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from agentflow_loop import procs, repo_env, resources
from agentflow_loop.staged_runner_records import (
    _env_secret_values, _ledger_ignored, _redact, append_slow_ledger)

UNIT_FIELDS = ["run_id", "unit", "kind", "status", "rc", "secs", "summary",
               "sha", "platform", "started_utc"]
DEFAULT_TIMEOUT_S = 600.0
COLLECT_TIMEOUT_S = 300.0
DEFAULT_PYTEST_CMD = ("uv", "run", "--no-sync", "pytest")
SUMMARY_RE = re.compile(
    r"(?:\b\d+\s+(?:passed|failed|error|errors|skipped|xfailed|xpassed|deselected)\b"
    r"|\bno tests ran\b)")
RUN_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


class TestRunnerError(RuntimeError):
    """A runner-side failure the CLI can print without a traceback."""


@dataclass(frozen=True)
class Unit:
    id: str
    kind: str
    command: str | None = None
    # Tests pytest's collect-only attributed to this unit's file (None when the
    # unit kind does not collect, e.g. `command`). The plan's units must account
    # for the collector's declared total - see UnitPlan.
    collected: int | None = None


class UnitPlan(list):
    """enumerate_units' return: the unit list plus the collector's declared totals.

    `expected_tests` is the total the collector itself reported (pytest's
    "N tests collected"); `accounted_tests` is the collected-test count of units
    an explicit --unit-glob filter removed - the declared delta between the
    collector's total and this plan. run_suite refuses a plan whose units do
    not account for `expected_tests`, so a dropped unit can never pass silently.
    """

    def __init__(self, units=(), *, expected_tests=None, accounted_tests=0):
        super().__init__(units)
        self.expected_tests = expected_tests
        self.accounted_tests = accounted_tests


@dataclass(frozen=True)
class UnitOutcome:
    unit: Unit
    status: str
    rc: int
    secs: float
    summary: str
    output: str
    started_utc: str


@dataclass
class RunResult:
    run_id: str
    run_dir: Path
    totals: dict
    rows: list[dict]
    ledger_added: int
    paused: bool

    @property
    def exit_code(self) -> int:
        return exit_code(self.totals, self.paused)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    return value.isoformat(timespec="seconds")


def platform_name() -> str:
    if sys.platform.startswith("win"):
        return "windows"
    if sys.platform.startswith("linux"):
        return "linux"
    if sys.platform == "darwin":
        return "darwin"
    return sys.platform


def default_run_id(suite: str, sha: str, started: datetime) -> str:
    safe_suite = re.sub(r"[^A-Za-z0-9_.-]+", "-", suite).strip("-") or "suite"
    return f"{safe_suite}-{sha}-{started:%Y%m%d}"


def _clip(text: str, limit: int = 200) -> str:
    clean = " ".join(str(text).strip().split())
    return clean if len(clean) <= limit else clean[:limit - 3].rstrip() + "..."


def summarize_output(output: str, status: str) -> str:
    """The pytest tail summary, or the first failure line when there is one."""
    lines = [line.strip() for line in (output or "").splitlines() if line.strip()]
    if status == "TIMEOUT":
        for line in lines:
            if "timed out after" in line:
                return _clip(line)
    for line in lines:
        if line.startswith(("FAILED ", "ERROR ")):
            return _clip(line)
    for line in reversed(lines):
        if SUMMARY_RE.search(line):
            return _clip(line)
    return _clip(lines[-1] if lines else status.lower())


def _collected_counts(output: str) -> tuple[list[str], dict[str, int]]:
    """(ordered unit file ids, per-file collected-item counts) from collect-only.

    AgentFlow's conftest prints guard lines after collection; only nodeids (or
    a bare `.py` line) are unit evidence, everything else is ignored. Items are
    deduped on the full normalized nodeid - parametrized ids like
    `test_x[1]`/`test_x[2]` are distinct items, a repeated line is not - so the
    per-file counts reconcile exactly against pytest's "N tests collected".
    """
    seen: dict[str, set[str]] = {}
    order: list[str] = []
    for raw in (output or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        nodeid = line.replace("\\", "/")
        candidate = nodeid.split("::", 1)[0]
        if not candidate.endswith(".py"):
            continue
        if candidate not in seen:
            seen[candidate] = set()
            order.append(candidate)
        seen[candidate].add(nodeid)
    return order, {path: len(seen[path]) for path in order}


def _collected_files(output: str) -> list[str]:
    order, _counts = _collected_counts(output)
    return order


COLLECTED_TOTAL_RE = re.compile(
    r"(\d+)\s+tests?\s+collected\b|collected\s+(\d+)\s+items?\b")


def _collect_total(output: str) -> int | None:
    """pytest's own 'N tests collected' figure, or None when it is absent."""
    for line in reversed((output or "").splitlines()):
        match = COLLECTED_TOTAL_RE.search(line)
        if match:
            return int(match.group(1) or match.group(2))
    return None


def _child_env(repo: Path) -> dict:
    """The unit's environment: the repo's own config decides how pytest runs.

    PYTEST_ADDOPTS is stripped because it belongs to whatever pytest session
    launched us, not to the unit: an outer `--basetemp` pin makes a child pytest
    inside that tree refuse to start, and outer `-k`/`--lf`/`-x` filters would
    silently skip unit tests. Units get their own per-run basetemp in argv
    instead, so tmp isolation never depends on the caller's env.
    """
    env = repo_env.clean_env(repo)
    env.pop("PYTEST_ADDOPTS", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _globbed_files(repo: Path, pattern: str | None) -> list[str] | None:
    """Existing repo files behind a unit glob, so a bounded proof need not collect 15k tests."""
    if not pattern:
        return None
    try:
        paths = list(repo.glob(pattern))
    except (OSError, ValueError, NotImplementedError):
        return []
    return sorted(p.relative_to(repo).as_posix() for p in paths
                  if p.is_file() and p.suffix == ".py")


def _pytest_files(repo: Path, *, runner, pytest_cmd, unit_glob=None, env=None, **_) -> list[Unit]:
    selected = _globbed_files(repo, unit_glob)
    if selected == []:
        return []
    argv = [*pytest_cmd, "--collect-only", "-q", "-p", "no:cacheprovider", *(selected or [])]
    try:
        code, out = runner(argv, cwd=repo, shell=False, timeout=COLLECT_TIMEOUT_S,
                           env=env if env is not None else _child_env(repo))
    except (OSError, subprocess.SubprocessError) as exc:
        raise TestRunnerError(f"pytest collection could not start: {exc}") from exc
    if code == "timeout":
        raise TestRunnerError(f"pytest collection timed out after {COLLECT_TIMEOUT_S:g}s")
    if code != 0:
        tail = _clip(out or "")
        raise TestRunnerError(f"pytest collection failed rc={code}: {tail}")
    order, counts = _collected_counts(out)
    total = _collect_total(out)
    parsed = sum(counts.values())
    if total is not None and parsed != total:
        # The collector's own total is the ground truth: if the nodeid parse
        # dropped or invented items, the unit plan is partial - refuse it.
        raise TestRunnerError(
            f"pytest collection reported {total} tests but {parsed} nodeids "
            "were parsed into units; refusing a partial plan")
    units = [Unit(path, "pytest-file", collected=counts[path]) for path in order]
    return UnitPlan(units, expected_tests=total)


def _command_unit(repo: Path, *, command=None, **_) -> list[Unit]:
    del repo
    if not command or not str(command).strip():
        raise TestRunnerError("suite 'command' needs --command")
    text = str(command).strip()
    if "\n" in text or "\r" in text:
        raise TestRunnerError("--command must be one line")
    return [Unit(text, "command", text)]


def enumerator_table():
    """Suite name -> enumerator; later unit kinds register here without touching the loop."""
    return {"pytest-files": _pytest_files, "command": _command_unit}


def _glob_inside_repo(pattern: str) -> bool:
    """A unit glob must stay inside the repo: no '..' segments, no absolute paths."""
    text = str(pattern).replace("\\", "/")
    if text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        return False
    parts = [part for part in text.split("/") if part not in ("", ".")]
    return all(part != ".." for part in parts)


def enumerate_units(repo, suite: str, *, unit_glob: str | None = None,
                    command: str | None = None, pytest_cmd=None,
                    runner=procs.run_killing_tree) -> UnitPlan:
    repo = Path(repo)
    if unit_glob is not None and not _glob_inside_repo(unit_glob):
        raise TestRunnerError(
            "--unit-glob must be a repo-relative pattern: no '..' segments "
            "or absolute paths")
    table = enumerator_table()
    if suite not in table:
        raise TestRunnerError(f"unknown suite {suite!r} (known: {', '.join(sorted(table))})")
    pytest_cmd = list(pytest_cmd or DEFAULT_PYTEST_CMD)
    units = table[suite](repo, runner=runner, pytest_cmd=pytest_cmd, command=command,
                         unit_glob=unit_glob)
    accounted = 0
    if unit_glob:
        kept, removed = [], []
        for unit in units:
            (kept if fnmatch.fnmatchcase(unit.id, unit_glob) else removed).append(unit)
        # Units the explicit glob removed are the accounted-for delta between
        # the collector's total and this plan.
        accounted = sum(unit.collected or 0 for unit in removed)
        units = kept
    base = units if isinstance(units, UnitPlan) else UnitPlan(units)
    # Build a fresh UnitPlan rather than mutating the enumerator's return, so a
    # cached/reused plan can never accumulate accounted_tests twice.
    plan = UnitPlan(base, expected_tests=base.expected_tests,
                    accounted_tests=base.accounted_tests + accounted)
    if not plan:
        # An empty collection is a failure, never a silent pass: a glob that
        # matched nothing or a suite that enumerates zero units must be loud.
        where = f" matching --unit-glob {unit_glob!r}" if unit_glob else ""
        raise TestRunnerError(f"suite {suite!r} collected no units{where}")
    return plan


def _git_sha(repo: Path, runner) -> str:
    try:
        code, out = runner(["git", "-C", str(repo), "rev-parse", "HEAD"], cwd=repo,
                           shell=False, timeout=15)
    except (OSError, subprocess.SubprocessError) as exc:
        raise TestRunnerError(f"git rev-parse could not start: {exc}") from exc
    if code != 0:
        raise TestRunnerError(f"git rev-parse HEAD failed rc={code} in {repo}")
    sha = (out or "").splitlines()[0].strip() if (out or "").splitlines() else ""
    if not sha:
        raise TestRunnerError(f"git rev-parse HEAD returned no sha in {repo}")
    return sha


def _unit_csv(run_dir: Path) -> Path:
    return run_dir / "units.csv"


def _read_rows(csv_path: Path) -> list[dict]:
    if not csv_path.exists():
        return []
    with csv_path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def _append_unit_row(run_dir: Path, row: dict) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    csv_path = _unit_csv(run_dir)
    needs_header = not csv_path.exists() or csv_path.stat().st_size == 0
    with csv_path.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=UNIT_FIELDS, lineterminator="\n")
        if needs_header:
            writer.writeheader()
        writer.writerow(row)
    with (run_dir / "units.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, separators=(",", ":")) + "\n")


def execute_unit(unit: Unit, repo: Path, timeout: float, *, runner=procs.run_killing_tree,
                 pytest_cmd=None, monotonic=time.monotonic, started_utc: str,
                 tmp_root: Path | None = None) -> UnitOutcome:
    pytest_cmd = list(pytest_cmd or DEFAULT_PYTEST_CMD)
    shell = unit.kind == "command"
    if unit.kind == "pytest-file":
        basetemp = ["--basetemp", str(tmp_root)] if tmp_root is not None else []
        cmd = [*pytest_cmd, "-q", "--durations=0", "-p", "no:cacheprovider",
               *basetemp, unit.id]
    elif unit.kind == "command":
        cmd = unit.command or unit.id
    else:
        return UnitOutcome(unit, "ERROR", -1, 0.0, f"unknown unit kind {unit.kind!r}",
                           "", started_utc)
    begin = monotonic()
    try:
        rc, output = runner(cmd, cwd=repo, shell=shell, timeout=timeout, env=_child_env(repo))
    except (OSError, subprocess.SubprocessError) as exc:
        return UnitOutcome(unit, "ERROR", -1, round(monotonic() - begin, 2),
                           _clip(f"runner error: {exc}"), "", started_utc)
    secs = round(max(0.0, monotonic() - begin), 2)
    if rc == "timeout":
        status, real_rc = "TIMEOUT", -1
    elif unit.kind == "command":
        status, real_rc = ("PASS" if rc == 0 else "FAIL"), int(rc)
    elif rc == 0:
        status, real_rc = "PASS", 0
    elif rc == 1:
        status, real_rc = "FAIL", 1
    elif rc == 5:
        # pytest's "no tests ran": an empty collection is its own status, never a
        # quiet SKIP - a suite that collected nothing must not read as a pass.
        status, real_rc = "EMPTY", 5
    else:
        status, real_rc = "ERROR", int(rc)
    return UnitOutcome(unit, status, real_rc, secs, summarize_output(output, status),
                       output or "", started_utc)


def _latest_rows(rows: list[dict]) -> list[dict]:
    latest: dict[str, dict] = {}
    order: list[str] = []
    for row in rows:
        unit = str(row.get("unit", ""))
        if unit not in latest:
            order.append(unit)
        latest[unit] = row
    return [latest[unit] for unit in order]


def _float(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _totals(rows: list[dict], plan: list[Unit],
            secrets: frozenset = frozenset()) -> dict:
    """Tally the plan's units; rows for units outside the plan do not count.

    `unrun` is the collected-minus-recorded gap: a unit the enumerator planned
    but that has no terminal row means the run is incomplete, and an incomplete
    run is a failed run - the same guard the shard driver needs. Plan ids are
    redacted the same way rows are, so a secret inside a command unit still
    matches its record.
    """
    counts = {name: 0 for name in ("pass", "fail", "timeout", "skip", "error", "empty")}
    planned_ids = {_redact(unit.id, secrets) for unit in plan}
    latest = [row for row in _latest_rows(rows) if row.get("unit") in planned_ids]
    done = 0
    for row in latest:
        key = str(row.get("status", "")).lower()
        if key in counts:
            counts[key] += 1
            done += 1
    unrun = max(0, len(plan) - done)
    return {"units": len(plan), **counts, "unrun": unrun,
            "secs": round(sum(_float(row.get("secs")) for row in latest), 2)}


def exit_code(totals: dict, paused: bool) -> int:
    if paused:
        return 2
    bad = totals["fail"] or totals["error"] or totals["timeout"] \
        or totals["empty"] or totals["unrun"]
    return 0 if not bad else 1


# Only these latest statuses make --resume skip a unit. FAIL, TIMEOUT, ERROR
# and EMPTY stay retryable: a resumed run re-attempts them. PAUSED is a marker,
# never a completion. SKIP is unreachable from this runner's rc mapping (rc 5
# records EMPTY) but stays a completed status because the interchange contract
# lets other writers - e.g. the cloud runner - emit it for the same schema.
_COMPLETED_STATUSES = {"PASS", "SKIP"}


def _completed_units(rows: list[dict]) -> set[str]:
    """Units --resume skips, judged by each unit's LATEST recorded status."""
    return {str(row.get("unit", "")) for row in _latest_rows(rows)
            if str(row.get("status", "")).upper() in _COMPLETED_STATUSES}


def _started_from_prior_run(run_dir: Path) -> str | None:
    try:
        data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data.get("started") if isinstance(data.get("started"), str) else None


def _prior_sha(run_dir: Path, rows: list[dict]) -> str | None:
    """The commit an existing run recorded: run.json first, else its unit rows."""
    try:
        data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        if isinstance(data.get("sha"), str) and data["sha"]:
            return data["sha"]
    except (OSError, ValueError):
        pass
    for row in reversed(rows):
        if row.get("sha"):
            return str(row["sha"])
    return None


def _write_run_json(run_dir: Path, *, run_id: str, suite: str, repo: Path, sha: str,
                    started: str, finished: str, totals: dict) -> None:
    doc = {"run_id": run_id, "suite": suite, "repo": str(repo), "sha": sha,
           "started": started, "finished": finished, "totals": totals}
    (run_dir / "run.json").write_text(json.dumps(doc, indent=1) + "\n", encoding="utf-8")


def _row(run_id: str, outcome: UnitOutcome, sha: str,
         secrets: frozenset = frozenset()) -> dict:
    return {"run_id": run_id, "unit": _redact(outcome.unit.id, secrets),
            "kind": outcome.unit.kind,
            "status": outcome.status, "rc": outcome.rc, "secs": outcome.secs,
            "summary": _redact(outcome.summary, secrets), "sha": sha,
            "platform": platform_name(),
            "started_utc": outcome.started_utc}


def run_suite(settings, repo, suite: str, *, state_dir=None, resume: bool = False,
              timeout_per_unit: float | None = None, run_id: str | None = None,
              unit_glob: str | None = None, ledger: bool = True,
              command: str | None = None, pytest_cmd=None,
              runner=procs.run_killing_tree, enough_ram=None,
              monotonic=time.monotonic, now=None, units: list[Unit] | None = None,
              sha: str | None = None) -> RunResult:
    """Run `suite` serially as recorded units and return its tally."""
    repo = Path(repo).resolve()
    if not repo.is_dir():
        raise TestRunnerError(f"repo does not exist: {repo}")
    timeout = float(timeout_per_unit if timeout_per_unit is not None else DEFAULT_TIMEOUT_S)
    if timeout <= 0:
        raise TestRunnerError("--timeout-per-unit must be positive")
    now = now or utc_now
    enough_ram = enough_ram or resources.enough_ram
    pytest_cmd = list(pytest_cmd or DEFAULT_PYTEST_CMD)
    started_dt = now()
    sha = _git_sha(repo, runner) if sha is None else sha
    run_id = run_id or default_run_id(suite, sha, started_dt)
    if not RUN_ID_RE.match(run_id):
        raise TestRunnerError("--run-id may use only letters, digits, dot, dash and underscore")
    secrets = _env_secret_values()
    if units is not None:
        # Keep a handed-in UnitPlan intact so its declared totals still check.
        plan = units if isinstance(units, UnitPlan) else list(units)
    else:
        plan = enumerate_units(
            repo, suite, unit_glob=unit_glob, command=command, pytest_cmd=pytest_cmd,
            runner=runner)
    if not plan:
        # An empty collection is a failure, never a silent pass: a glob that
        # matched nothing or a suite that enumerates zero units must be loud.
        where = f" matching --unit-glob {unit_glob!r}" if unit_glob else ""
        raise TestRunnerError(f"suite {suite!r} collected no units{where}")
    if isinstance(plan, UnitPlan) and plan.expected_tests is not None:
        # The collector's own total is ground truth: every planned unit's
        # per-file count plus the explicitly glob-removed delta must account
        # for it exactly - a dropped unit fails the run before it starts.
        counted = sum(unit.collected or 0 for unit in plan) + plan.accounted_tests
        missing = [unit.id for unit in plan if unit.collected is None]
        if missing or counted != plan.expected_tests:
            raise TestRunnerError(
                f"unit plan does not account for the collected total: "
                f"{counted} of {plan.expected_tests} tests"
                + (f"; units without a count: {', '.join(missing)}" if missing else ""))
    state_root = Path(state_dir) if state_dir is not None else Path(settings.state_dir)
    run_dir = state_root / "test_runs" / run_id
    rows = _read_rows(_unit_csv(run_dir))
    if resume:
        # A named run id must never mix units across commits: the default id
        # embeds the sha, so a mismatch here means --run-id was reused on a
        # different HEAD - refuse loudly instead of silently resuming.
        prior_sha = _prior_sha(run_dir, rows)
        if prior_sha and prior_sha != sha:
            raise TestRunnerError(
                f"run {run_id!r} recorded sha {prior_sha} but HEAD is {sha}; "
                "refusing to resume across commits - pick a new --run-id")
    completed = _completed_units(rows)
    started = _started_from_prior_run(run_dir) or _iso(started_dt)
    if ledger and _ledger_ignored(repo, runner):
        print("test-runner: warning: docs/state/slow-tests.csv is gitignored in "
              f"{repo}; slow-test rows will not be committed", file=sys.stderr)
    ledger_added = 0

    for unit in plan:
        unit_key = _redact(unit.id, secrets)
        if resume and unit_key in completed:
            continue
        ok, why = enough_ram(settings)
        if not ok:
            outcome = UnitOutcome(unit, "PAUSED", -1, 0.0, _clip(why), "", _iso(now()))
            row = _row(run_id, outcome, sha, secrets)
            _append_unit_row(run_dir, row)
            rows.append(row)
            break
        outcome = execute_unit(unit, repo, timeout, runner=runner, pytest_cmd=pytest_cmd,
                               monotonic=monotonic, started_utc=_iso(now()),
                               tmp_root=run_dir / "pt")
        row = _row(run_id, outcome, sha, secrets)
        _append_unit_row(run_dir, row)
        rows.append(row)
        completed.add(unit_key)
        ledger_added += append_slow_ledger(repo, unit, outcome, sha, enabled=ledger, now=now)

    totals = _totals(rows, plan, secrets)
    paused = any(row.get("status") == "PAUSED" for row in _latest_rows(rows))
    _write_run_json(run_dir, run_id=run_id, suite=suite, repo=repo, sha=sha,
                    started=started, finished=_iso(now()), totals=totals)
    return RunResult(run_id, run_dir, totals, rows, ledger_added, paused)
