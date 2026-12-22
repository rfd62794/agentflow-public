"""Roadmap milestone exit on evidence the harness already produces.

A milestone used to exit only when its `test:` entry - the whole suite - passed
when propel ran it inline under a 900 s cap. On this Tower the full suite takes
over an hour and a dirty checkout skips the run, so no milestone could ever
exit (M1 sat `active` from 2026-09-22). Robert's rule since 2026-10-21 is
package-scoped verify plus a nightly full backstop, so the exit reads that
evidence instead of re-running it:

  steps   every step is `done`, or its linked directive row is Done/Superseded
  suite   a bare full-suite `test:` entry is answered by the newest sha-keyed
          Evidence record (`<state_dir>/evidence/<repo>__<head>.json`) for the
          default branch whose `run_tier` is full: green passes, red fails,
          missing or older than `[propel] full_suite_max_age_hours` is
          "waiting on nightly full suite" - unmeasured, never a failure
  other   `file` / `grep` entries and scoped `test` entries are unchanged

Everything here is pure: file reads of the repo and the state dir, no
subprocess, no network, no model. `propel._exit_check` and the read-only
`agentflow propel --status` both call `assess_milestone`, so the status view
and the engine can never disagree about what blocks an exit.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_FULL_SUITE_MAX_AGE_H = 48.0
DEFAULT_BRANCHES = ("main", "master")
#: queue-row statuses that finish a step for exit purposes
COMPLETE_ROWS = ("Done", "Superseded")
WAITING = "waiting on nightly full suite"

_PYTEST_RE = re.compile(r"(^|[\s/\\])(pytest|py\.test)(\.exe)?(\s|$)")
#: a pytest argument that names tests: a path, a node id, a test file or dir
_SCOPED_ARG_RE = re.compile(r"[/\\]|::|\.py\b|(^|\s)tests?_|tests?$|(^|\s)-k\s|(^|\s)-m\s")


def is_full_suite_cmd(cmd: object) -> bool:
    """True for a `test:` command that runs the whole suite: pytest (or a
    `recipe:` verify run) with nothing selecting a path, node id, -k or -m.
    A scoped command names what it runs and is measured as before."""
    text = str(cmd or "").strip()
    if not text:
        return False
    if text.startswith("recipe:"):
        return True
    match = _PYTEST_RE.search(text)
    if match is None:
        return False
    return _SCOPED_ARG_RE.search(text[match.end():]) is None


# --------------------------------------------------------------------- suite evidence


@dataclass
class FullSuite:
    status: str                 # green | red | stale | missing
    at: str = ""
    sha: str = ""
    passed: int = 0
    detail: str = ""


def _aware(value) -> datetime | None:
    """An iso string or datetime as an aware UTC datetime; a naive value is
    this machine's local time (propel's `now` is naive local)."""
    try:
        dt = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt.astimezone(timezone.utc)


def _int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def latest_full_suite(state_dir, repo: str, now, *,
                      max_age_hours: float = DEFAULT_FULL_SUITE_MAX_AGE_H,
                      branches=DEFAULT_BRANCHES) -> FullSuite:
    """The newest full-tier Evidence record for `repo` on a default branch.

    Only a run that judged the suite counts: `run_tier == "full"` AND a
    full-suite `cmd` (`recipe:<repo>` or a bare pytest; no cmd is not full), at least one test passed, no verify error or timeout.
    A branch's own full run is not the default branch's state, so only
    `branches` are read - the nightly backstop is a run of main."""
    best = None
    try:
        files = sorted((Path(state_dir) / "evidence").glob("*__*.json"))
    except (OSError, TypeError):
        files = []
    for path in files:
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(rec, dict) or str(rec.get("repo") or "") != repo \
                or str(rec.get("branch") or "") not in branches:
            continue
        suite = rec.get("suite")
        if not isinstance(suite, dict) or suite.get("verify_error") or suite.get("timed_out"):
            continue
        # run_tier defaults to "full" for every verify, scoped --suite runs
        # included, so it is necessary but never sufficient: the command must
        # itself be the whole suite (a `recipe:` run or a bare pytest).
        full = suite.get("run_tier") == "full" and is_full_suite_cmd(suite.get("cmd"))
        if not full or _int(suite.get("passed")) < 1:
            continue
        at = _aware(rec.get("at"))
        if at is None:
            continue
        if best is None or at > best[0]:
            best = (at, rec, suite)
    if best is None:
        return FullSuite("missing", detail=f"{WAITING}: no full-suite record for "
                                           f"{repo} on {'/'.join(branches)}")
    at, rec, suite = best
    sha = str(rec.get("head") or "")[:12]
    bad = _int(suite.get("failed")) + _int(suite.get("error")) + _int(suite.get("errors"))
    out = FullSuite("green" if bad == 0 else "red", at=at.isoformat(timespec="seconds"),
                    sha=sha, passed=_int(suite.get("passed")))
    now_dt = _aware(now)
    age_h = (now_dt - at).total_seconds() / 3600 if now_dt is not None else None
    stamp = f"{sha} {out.at}"
    if bad:
        out.detail = f"full suite red at {stamp}: {bad} failing"
    elif age_h is None or age_h > float(max_age_hours):
        out.status = "stale"
        age = "undatable clock" if age_h is None else f"{age_h / 24:.1f} days old"
        out.detail = f"{WAITING}: newest green record {stamp} is {age} (max {max_age_hours:g} h)"
    else:
        out.detail = f"full suite green at {stamp} ({out.passed} passed)"
    return out


def full_suite_verdict(state_dir, repo: str, now, *,
                       max_age_hours: float = DEFAULT_FULL_SUITE_MAX_AGE_H):
    """`(True|False|None, why)` for a full-suite `test:` entry - propel's
    `_holds` shape. None (unmeasured) means the milestone waits."""
    fs = latest_full_suite(state_dir, repo, now, max_age_hours=max_age_hours)
    if fs.status == "green":
        return True, fs.detail
    if fs.status == "red":
        return False, fs.detail
    return None, fs.detail


# --------------------------------------------------------------------- steps and rows


def row_file(directive: object) -> str:
    """The queue row's filename inside docs/directives/, from either form a
    step carries it in: a bare `X_Directive.md` or `docs/directives/X_Directive.md`."""
    text = str(directive or "").strip().replace("\\", "/")
    return text[len("docs/directives/"):] if text.startswith("docs/directives/") else text


def derive_status(row_status: str | None) -> str:
    """The roadmap's own step vocabulary from a queue row's status. Done ->
    done; a row that exists and is live (Draft, Queued, Approved, In progress,
    Review, Blocked) -> queued; no row, or a Superseded one -> pending (the
    same moves propel's sync makes)."""
    if row_status == "Done":
        return "done"
    if row_status in (None, "", "Superseded"):
        return "pending"
    return "queued"


@dataclass
class StepView:
    id: str
    title: str
    yaml_status: str
    directive: str
    row: str                    # the row's status, "" when none
    derived: str                # derive_status(row)
    complete: bool              # counts toward the milestone exit
    note: str = ""              # why it is open, or a yaml/row mismatch


def step_view(step, root, read_row) -> StepView:
    row = ""
    if step.directive:
        state = read_row(Path(root), row_file(step.directive))
        row = str(getattr(state, "status", "") or "") if state is not None else ""
    derived = derive_status(row)
    complete = step.status == "done" or row in COMPLETE_ROWS
    if complete:
        note = "" if derived == step.status or step.status == "done" \
            else f"yaml says {step.status or '?'}, row {row}"
    elif not step.directive:
        note = "no directive linked"
    elif not row:
        note = f"directive {row_file(step.directive)} has no readable queue row"
    else:
        note = f"row {row}"
    if not complete and derived != step.status and row:
        note += f" (yaml says {step.status or '?'})"
    return StepView(step.id, step.title, step.status, step.directive, row, derived,
                    complete, note)


# --------------------------------------------------------------------- the assessment


@dataclass
class Assessment:
    milestone: str
    title: str
    status: str
    steps: list[StepView] = field(default_factory=list)
    checks: list[tuple[str, bool | None, str]] = field(default_factory=list)
    verdict: bool | None = None     # True: may exit; False: not met; None: waiting
    blockers: list[str] = field(default_factory=list)


def _label(entry: dict) -> str:
    key, value = next(iter(entry.items()))
    if key == "grep":
        value = value if isinstance(value, dict) else {}
        return f"grep {value.get('path')} /{value.get('pattern')}/"
    return f"{key} {value}"


def assess_milestone(milestone, root, *, holds, read_row) -> Assessment:
    """Every exit entry and every step of one milestone, with what blocks it.

    `holds(entry) -> (True|False|None, why)` measures one exit entry (propel's
    `_holds`, or a read-only one for the status view); `read_row(root, file)`
    returns the queue state of a directive file or None. The verdict is False
    when anything fails, None when nothing failed but something is unmeasured
    or a step is still open, True only when every entry holds and every step
    is complete."""
    out = Assessment(milestone.id, milestone.title, milestone.status)
    failed = unmeasured = False
    for entry in milestone.exit:
        ok, why = holds(entry)
        out.checks.append((_label(entry), ok, why))
        if ok is False:
            failed = True
            out.blockers.append(f"exit not met: {why}")
        elif ok is None:
            unmeasured = True
            out.blockers.append(f"exit unmeasured: {why}")
    for step in milestone.steps:
        view = step_view(step, root, read_row)
        out.steps.append(view)
        if not view.complete:
            out.blockers.append(f"step {step.id} open: {view.note}")
    open_steps = any(not s.complete for s in out.steps)
    out.verdict = False if failed else (None if unmeasured or open_steps else True)
    return out


def render(assessments, *, active_id: str = "") -> str:
    """The read-only text view: one block per milestone, a line per step with
    the queue row's status, and what blocks the exit."""
    lines = []
    for a in assessments:
        flag = "ACTIVE" if a.milestone == active_id else a.status
        lines.append(f"{a.milestone} [{flag}] {a.title}")
        for s in a.steps:
            mark = "x" if s.complete else " "
            row = s.row or "no row"
            note = f"  - {s.note}" if s.note and not s.complete else (f"  ({s.note})" if s.note else "")
            lines.append(f"  [{mark}] {s.id:<7} step={s.derived:<7} row={row:<11} "
                         f"yaml={s.yaml_status or '?':<7}{note}")
        for label, ok, why in a.checks:
            state = {True: "holds", False: "NOT MET", None: "unmeasured"}[ok]
            tail = "" if why == label.replace(" /", " ").split(" /")[0] or why in label else f" - {why}"
            lines.append(f"  exit {state:<10} {label}{tail}")
        if a.milestone == active_id or a.verdict is True:
            verdict = {True: "may exit", False: "cannot exit",
                       None: "waiting"}[a.verdict]
            lines.append(f"  => {verdict}")
        if a.milestone == active_id and a.blockers:
            lines.extend(f"     blocks: {b}" for b in a.blockers)
    return "\n".join(lines)
