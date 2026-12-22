"""Queue health: depth and oldest-row age per status (Queue_Health_Depth_And_Age_Directive).

The two numbers every durable-queue design watches are depth per state and the
age of the oldest item in it. wip.py caps Review/In-progress and names stale
Blocked rows, but nothing reported the pair across the six live statuses per
repo and harness-wide - so an Approved row could sit for days with no lane
free and nothing said so. This module is the visibility half only: it reads,
it never acts. The pure core takes injected rows and `now` (the same posture
wip.py's seams + caller-clock take); the two thin wrappers - `doctor_findings`
and `report_lines` - are the one call doctor's findings() and daily_report's
build() each make.

Rows are scanner DirectiveInfo (or anything with the same attrs: `repo`,
`path`, `status`, `has_queue_block`, `queue_log`, `last_modified`). Only
queue-block rows in a live status count - a legacy file carrying a matching
header is not queue work, the same rule wip.counts applies.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import scorecard

#: The six live queue statuses, in queue order. Done/Superseded/Canceled are
#: terminal - their depth is not health signal.
STATUSES = ("Draft", "Queued", "Approved", "In progress", "Review", "Blocked")

#: [queue] age_warn_hours defaults: hours a status's oldest row may sit before
#: a queue-age warning. Review 48 matches [wip] review_slow_hours, Blocked 72
#: matches blocked_days (3d), In progress 6 matches the ownership lease's
#: ownership_stale_in_progress_hours.
AGE_WARN_HOURS = {"Draft": 168.0, "Queued": 72.0, "Approved": 24.0,
                  "In progress": 6.0, "Review": 48.0, "Blocked": 72.0}

#: [queue] depth_warn defaults: harness-wide row count per status before a
#: queue-depth warning. Only these statuses carry a depth warn by default;
#: config may add any live status.
DEPTH_WARN = {"Review": 12, "Blocked": 10, "Approved": 8}

#: Leading timestamp on a status-log line: "2026-10-10 11:53 · actor · ..." or
#: a date-only stamp. Transition lines and bookkeeping lines (worktree notes)
#: both count - the newest stamped line is the row's last touch.
_STAMP_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}(?: \d{2}:\d{2})?)")


@dataclass(frozen=True)
class Finding:
    """One queue-health warning, shaped exactly like doctor.Finding so a
    findings() list can carry it untouched."""
    check_id: str          # "queue-age.<repo>.<status>" | "queue-depth.<status>"
    severity: str          # "warn" for every finding this module emits
    message: str
    fix_hint: str = ""
    repairable: bool = False
    data: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Thresholds:
    """[queue] age_warn_hours / depth_warn tables with defaults. Built through
    from_queue/from_settings so a bad value falls back to its default, never
    raises."""
    age_warn_hours: dict = field(default_factory=lambda: dict(AGE_WARN_HOURS))
    depth_warn: dict = field(default_factory=lambda: dict(DEPTH_WARN))

    @classmethod
    def from_queue(cls, queue) -> "Thresholds":
        """`[queue]` dict -> Thresholds; a non-dict section or a non-numeric,
        non-positive value keeps the default."""
        queue = queue if isinstance(queue, dict) else {}
        age, depth = dict(AGE_WARN_HOURS), dict(DEPTH_WARN)
        table = queue.get("age_warn_hours")
        if isinstance(table, dict):
            for status in STATUSES:
                v = table.get(status)
                if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
                    age[status] = float(v)
        table = queue.get("depth_warn")
        if isinstance(table, dict):
            for status, v in table.items():
                if status in STATUSES and isinstance(v, (int, float)) \
                        and not isinstance(v, bool) and v > 0:
                    depth[status] = int(v)
        return cls(age_warn_hours=age, depth_warn=depth)

    @classmethod
    def from_settings(cls, settings) -> "Thresholds":
        return cls.from_queue(getattr(settings, "queue", None))


def _snake(text: str) -> str:
    return "".join(c if c.isalnum() else "_" for c in str(text).strip().lower()).strip("_")


def _protected_repos() -> frozenset:
    try:
        from directive_queue_mcp import config as qconfig
        return frozenset(qconfig.PROTECTED_REPOS)
    except Exception:                                                    # noqa: BLE001
        return frozenset()


def default_seams() -> SimpleNamespace:
    """The real workspace scan; tests inject their own `scan`."""
    from directive_queue_mcp import scanner
    return SimpleNamespace(scan=lambda root: scanner.scan_workspace(Path(root)))


def _newest_log_at(row) -> datetime | None:
    """The newest timestamped status-log line, or None when none parses."""
    newest = None
    for raw in getattr(row, "queue_log", ()) or ():
        m = _STAMP_RE.match(str(raw).strip().lstrip("- ").strip())
        if not m:
            continue
        when = scorecard._when(m.group(1))
        if when is not None and (newest is None or when > newest):
            newest = when
    return newest


def age_hours(row, now: datetime) -> float:
    """Hours since the row's newest status-log entry; file mtime when the log
    has no parsable stamp, 0.0 when neither answers."""
    newest = _newest_log_at(row)
    if newest is None:
        mtime = getattr(row, "last_modified", None)
        if isinstance(mtime, (int, float)) and not isinstance(mtime, bool) and mtime > 0:
            newest = datetime.fromtimestamp(mtime)
    if newest is None:
        return 0.0
    return max(0.0, (now - newest).total_seconds() / 3600.0)


def picture(rows, now: datetime, protected=None) -> dict:
    """`{status: {depth, oldest_hours, oldest_file, protected_excluded, repos}}`
    for the six live statuses. `depth`/`oldest_*` are harness-wide; `repos`
    carries the same three fields per repo. Rows in a protected repo never
    enter the numbers - they only grow `protected_excluded`, the "reported as
    excluded" half. `protected` defaults to the install's PROTECTED_REPOS."""
    prot = set(_protected_repos() if protected is None else protected)
    pic = {s: {"depth": 0, "oldest_hours": None, "oldest_file": None,
               "protected_excluded": 0, "repos": {}} for s in STATUSES}
    for row in rows:
        status = getattr(row, "status", None)
        if status not in pic or not getattr(row, "has_queue_block", False):
            continue
        repo = str(getattr(row, "repo", "") or "")
        if repo in prot:
            pic[status]["protected_excluded"] += 1
            continue
        name = getattr(getattr(row, "path", None), "name", "?")
        hours = age_hours(row, now)
        entry = pic[status]
        entry["depth"] += 1
        if entry["oldest_hours"] is None or hours > entry["oldest_hours"]:
            entry["oldest_hours"], entry["oldest_file"] = hours, f"{repo}/{name}"
        rentry = entry["repos"].setdefault(
            repo, {"depth": 0, "oldest_hours": None, "oldest_file": None})
        rentry["depth"] += 1
        if rentry["oldest_hours"] is None or hours > rentry["oldest_hours"]:
            rentry["oldest_hours"], rentry["oldest_file"] = hours, f"{repo}/{name}"
    return pic


def findings(pic, thresholds: Thresholds) -> list[Finding]:
    """One `queue-age` warning per (status, repo) whose oldest row is over the
    status's age_warn_hours, and one `queue-depth` warning per status whose
    harness-wide depth exceeds depth_warn. Protected rows are already out of
    the picture; nothing here ever fires on them."""
    out: list[Finding] = []
    for status in STATUSES:
        entry = pic.get(status) or {}
        warn = thresholds.age_warn_hours.get(status)
        for repo in sorted(entry.get("repos") or {}):
            rentry = entry["repos"][repo]
            oldest = rentry.get("oldest_hours")
            if warn is not None and oldest is not None and oldest > warn:
                out.append(Finding(
                    check_id=f"queue-age.{_snake(repo)}.{_snake(status)}",
                    severity="warn",
                    message=(f"queue-age: {repo} {status} oldest "
                             f"{oldest:.1f}h > {warn:g}h - {rentry.get('oldest_file')}"),
                    data={"status": status, "repo": repo,
                          "oldest_hours": round(oldest, 2),
                          "threshold_hours": warn,
                          "file": rentry.get("oldest_file")}))
        dwarn = thresholds.depth_warn.get(status)
        depth = int(entry.get("depth") or 0)
        if dwarn is not None and depth > dwarn:
            out.append(Finding(
                check_id=f"queue-depth.{_snake(status)}",
                severity="warn",
                message=(f"queue-depth: {status} depth {depth} > {dwarn} "
                         "across the workspace"),
                data={"status": status, "depth": depth, "threshold": dwarn}))
    return out


def _scan_of(seams):
    scan = getattr(seams, "scan", None) if seams is not None else None
    return scan or default_seams().scan


def doctor_findings(settings, now: datetime | None = None, seams=None) -> list[Finding]:
    """doctor's one call: scan -> picture -> [queue] thresholds -> warnings."""
    rows = _scan_of(seams)(getattr(settings, "workspace", "."))
    pic = picture(rows, now or datetime.now(),
                  protected=getattr(settings, "protected", None))
    return findings(pic, Thresholds.from_settings(settings))


def report_picture(workspace_root, now: datetime, *, settings=None, seams=None) -> dict:
    """picture() over a workspace scan - the seams' `scan` when it carries one
    (daily_report's never does; the real scanner answers then), protected
    repos from settings, else PROTECTED_REPOS."""
    rows = _scan_of(seams)(workspace_root)
    prot = getattr(settings, "protected", None) if settings is not None else None
    return picture(rows, now, protected=prot)


def _table_lines(pic) -> tuple:
    lines = ["", "## Queue health",
             "| Status | Depth | Oldest h | Oldest file | Protected excluded |",
             "|---|---|---|---|---|"]
    for status in STATUSES:
        e = pic.get(status) or {}
        oldest = e.get("oldest_hours")
        lines.append(
            f"| {status} | {e.get('depth', 0)} | "
            f"{f'{oldest:.1f}' if oldest is not None else '-'} | "
            f"{e.get('oldest_file') or '-'} | {e.get('protected_excluded', 0)} |")
    return tuple(lines)


def report_lines(workspace_root, now: datetime, *, settings=None, seams=None,
                 gaps=None) -> tuple | None:
    """The daily report's one call: the "## Queue health" section as markdown
    lines (header included), or None when the picture could not be built -
    then `gaps` gets the named reason, same posture as the wip/lint sections."""
    try:
        pic = report_picture(workspace_root, now, settings=settings, seams=seams)
    except Exception as exc:                                            # noqa: BLE001
        if gaps is not None:
            gaps.append(f"queue health: agentflow_loop.queue_health failed ({exc})")
        return None
    return _table_lines(pic)
