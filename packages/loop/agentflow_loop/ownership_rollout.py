"""Ownership-sweep rollout evidence + the renewed-forever lease report.

Two read-only eyes on the parent's sweep (`ownership_sweep.py`) and the
`claims.json` lease rows:

* `summarize` turns the sweep's dry-run plan lines (the
  `ownership (<kind>) would <action>` entries the parent logs through the
  shared tick log) into the enable evidence: beats observed, actions planned
  and `false_positive_risk` - the plans whose row then MOVED inside an hour,
  meaning a live sweep would have released live work. `agentflow doctor`
  prints the summary while `ownership_sweep_dry_run` is on and says
  `ready-to-enable` only past READY_BEATS with zero risk; the enable edit
  itself stays Robert's.
* `renewed_forever` flags claims rows (interactive claims, entity leases,
  draft claims) held past the [queue] bounds with no status-log entry on
  their row - renewed forever is a signal worth seeing, but releasing stays
  a human or overseer act through the existing verbs. Doctor warns and the
  daily report lists them.

Nothing here writes, releases, reassigns or revokes; every machine touch
sits behind an injectable seam.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from pathlib import Path

from agentflow_loop import leases as lease_store

READY_BEATS = 20                 # beats of clean dry-run evidence before "ready-to-enable"
RISK_WINDOW = timedelta(hours=1)  # a row moving within this of a plan = false-positive risk
DEFAULT_MAX_RENEWALS = 48        # [queue] lease_max_renewals fallback
DEFAULT_MAX_AGE_HOURS = 24       # [queue] lease_max_age_hours fallback

#: `_log()` writes `"%Y-%m-%d %H:%M:%S <line>"`; a beat ends at its tick summary.
_LOG_LINE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s+(.*)$")
_BEAT_PREFIX = "tick {"
_WOULD_RE = re.compile(r"^ownership \([a-z-]+\) would (\w[\w ]*?)[: ]")
_WOULD_RELEASE_RE = re.compile(r"^ownership \([a-z-]+\) would release: (\S+)")
_WOULD_REASSIGN_RE = re.compile(r"^ownership \([a-z-]+\) would reassign to \S+: (\S+)")
_UNSAFE_RE = re.compile(r"^ownership \([a-z-]+\): .+ unsafe\b")


def _stamp(line: str) -> tuple:
    """(timestamp, message) of one tick-log line; (None, line) when unmarked."""
    m = _LOG_LINE_RE.match(line or "")
    if not m:
        return None, line or ""
    try:
        return datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"), m.group(2)
    except ValueError:
        return None, line or ""


def _beats_of(lines) -> list:
    """Group log lines into beats: a beat ends at its `tick {...}` summary
    line. A trailing run with no marker yet is a beat still in progress."""
    beats, cur = [], []
    for line in lines:
        cur.append(line)
        _ts, msg = _stamp(line)
        if msg.startswith(_BEAT_PREFIX):
            beats.append(cur)
            cur = []
    if cur:
        beats.append(cur)
    return beats


def _epoch(value) -> float | None:
    """datetime | epoch seconds | ISO string -> epoch seconds; None else."""
    if isinstance(value, datetime):
        return value.timestamp()
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value).timestamp()
        except ValueError:
            return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _num(value, default: float) -> float:
    """`value` as a positive number, else `default` - same guard the sweep uses."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return default
    return value


def _risk(label: str, planned_at: datetime, events) -> str | None:
    """The false-positive line when the row's status moved inside RISK_WINDOW
    after this plan: the dry-run was about to release live work. Status-log
    stamps carry minute precision, so a change in the plan's own minute counts."""
    floor = planned_at.replace(second=0, microsecond=0)
    hits = [e for e in events if floor <= e <= planned_at + RISK_WINDOW]
    if not hits:
        return None
    newest = max(hits)
    mins = max(0, int((newest - planned_at).total_seconds() // 60))
    return (f"{label}: status changed at {newest:%Y-%m-%d %H:%M} "
            f"({mins}m after the plan)")


def summarize(log_lines, *, last_beats: int = READY_BEATS,
              status_changes=None) -> dict:
    """Rollout evidence from the sweep's dry-run plan lines.

    `log_lines` are tick-log lines (timestamped, injected in tests); beats are
    `tick {...}`-terminated groups and only the last `last_beats` count.
    `status_changes` maps a queue label (`<repo>/<file>`) to the status-log
    entry timestamps of that row - what the plan's would-release rows then
    did is what makes a plan a false-positive risk.

    Returns `{beats, planned, unsafe, would_release, would_reassign,
    false_positive_risk}` - counts, plus one line per risky plan."""
    changes = {str(k): [e for e in v if isinstance(e, datetime)]
               for k, v in (status_changes or {}).items()}
    out = {"beats": 0, "planned": 0, "unsafe": 0, "would_release": 0,
           "would_reassign": 0, "false_positive_risk": []}
    beats = _beats_of(list(log_lines or ()))[-max(1, int(last_beats)):]
    out["beats"] = len(beats)
    for beat in beats:
        for raw in beat:
            ts, msg = _stamp(raw)
            if _UNSAFE_RE.match(msg):
                out["unsafe"] += 1
                continue
            if not _WOULD_RE.match(msg):
                continue
            out["planned"] += 1
            release = _WOULD_RELEASE_RE.match(msg)
            if release is not None:
                out["would_release"] += 1
                label = release.group(1)
                if ts is not None:
                    hit = _risk(label, ts, changes.get(label) or ())
                    if hit is not None:
                        out["false_positive_risk"].append(hit)
            elif _WOULD_REASSIGN_RE.match(msg):
                out["would_reassign"] += 1
    return out


def ready(summary: dict) -> bool:
    """The enable gate: at least READY_BEATS of dry-run, zero measured risk."""
    return int(summary.get("beats") or 0) >= READY_BEATS \
        and not summary.get("false_positive_risk")


def renewed_forever(leases, now, *, max_renewals, max_age_hours) -> list[str]:
    """The `lease-renewed-forever: ...` lines for claims rows kept alive past
    the bounds with no row progress.

    `leases` is the loaded claims map (or row list); each row carries `kind`,
    `key`, `holder`, `claimed_at`, `expires_at`, `ttl_s` like `leases.py`
    stores them, plus `last_log_at` - the newest status-log stamp on the row
    the key names (caller's inject; None when the row never moved). A row is
    flagged when its renewal count tops `max_renewals` or its claim tops
    `max_age_hours`, and the row shows no status-log entry inside that span.
    Rows with an explicit `renewals` count are taken at face value; without
    one, renewals are estimated as elapsed/ttl - every holder rewrites
    `claimed_at` on renew, so a long-held row is a kept-alive row either way."""
    now_s = _epoch(now)
    if now_s is None:
        return []
    rows = leases.values() if isinstance(leases, dict) else (leases or ())
    out = []
    for e in rows:
        if not isinstance(e, dict):
            continue
        expires = _epoch(e.get("expires_at"))
        if expires is not None and expires <= now_s:
            continue                     # already dead - not renewed forever
        claimed = _epoch(e.get("claimed_at"))
        if claimed is None or claimed > now_s:
            continue                     # no clock (or a future clock) to judge by
        ttl = _num(e.get("ttl_s"), lease_store.DEFAULT_TTL_S)
        explicit = e.get("renewals")
        renewals = int(explicit) if isinstance(explicit, (int, float)) \
            and not isinstance(explicit, bool) else int((now_s - claimed) // ttl)
        age_h = (now_s - claimed) / 3600.0
        over_renew = renewals > max_renewals
        over_age = age_h > max_age_hours
        if not over_renew and not over_age:
            continue
        # "no corresponding progress": no status-log entry on its row in the
        # span - the window is the bound it crossed, never longer than the age.
        span_start = max(claimed, now_s - max_age_hours * 3600.0)
        last = _epoch(e.get("last_log_at"))
        if last is not None and last >= span_start:
            continue                     # the row moved inside the window
        kind = str(e.get("kind") or "?")
        key = str(e.get("key") or "?")
        holder = str(e.get("holder") or "?")
        why = []
        if over_renew:
            why.append(f"~{renewals} renewals (> {max_renewals})")
        if over_age:
            why.append(f"held {int(age_h)}h (> {max_age_hours}h)")
        out.append(f"lease-renewed-forever: {holder} holds {kind}:{key} "
                   f"({'; '.join(why)}; no status-log entry on its row in the window)")
    return out


# ---- the doctor / daily-report side (the only I/O; every seam injectable) ----


def _tick_log_lines(settings, *, tail_bytes: int = 1 << 20) -> list[str]:
    """The tail of the tick log - enough lines for many more than READY_BEATS."""
    path = getattr(settings, "log_file", None)
    if path is None:
        state_dir = getattr(settings, "state_dir", None)
        if state_dir is None:
            return []
        path = Path(state_dir) / "agentflow.log"
    try:
        data = Path(path).read_bytes()
    except OSError:
        return []
    return data[-tail_bytes:].decode("utf-8", errors="replace").splitlines()


def _queue_stamps(directives) -> dict:
    """label (`<repo>/<file>`) -> every parseable status-log timestamp on the
    row - what both the risk check and the row-progress check need."""
    from directive_queue_mcp import queue_block
    out = {}
    for d in directives or ():
        repo = str(getattr(d, "repo", "") or "")
        name = getattr(getattr(d, "path", None), "name", "") or ""
        if not repo or not name:
            continue
        stamps = []
        for entry in getattr(d, "queue_log", ()) or ():
            m = queue_block._LOG_TS_RE.match(str(entry).lstrip("- "))
            if m:
                try:
                    stamps.append(datetime.strptime(m.group(1), "%Y-%m-%d %H:%M"))
                except ValueError:
                    continue
        out[f"{repo}/{name}"] = stamps
    return out


def _row_events(key: str, events: dict) -> list:
    """The status-log stamps on the row a lease key names: `repo/file` keys
    verbatim, bare names (`draft:X.md`, `directive:X.md`, `mailbox:...`) map
    to the queue row(s) with that filename."""
    if key in events:
        return list(events[key])
    if "/" in key:
        return []
    return [e for label, evs in events.items()
            if label.rsplit("/", 1)[-1] == key for e in evs]


def _scan(settings, scan) -> tuple:
    """(directives, ok): the workspace scan or the injected rows. The renewal
    check cannot judge progress without rows - False means 'skip, do not
    warn', never 'warn blind'."""
    if scan is not None:
        try:
            return list(scan() if callable(scan) else scan), True
        except Exception:                                       # noqa: BLE001
            return [], False
    try:
        from directive_queue_mcp import scanner
        return scanner.scan_workspace(Path(settings.workspace)), True
    except Exception:                                           # noqa: BLE001
        return [], False


def _held(settings, held):
    """The claims rows: injected, else `<state_dir>/claims.json` via leases.load
    (its lock + expiry-drop included)."""
    if held is not None:
        return held
    state_dir = getattr(settings, "state_dir", None)
    if state_dir is None:
        return {}
    try:
        return lease_store.load(Path(state_dir))
    except Exception:                                           # noqa: BLE001
        return {}


def _enrich(held, events) -> list:
    """claims rows with `last_log_at` injected: the newest status-log stamp on
    the row the lease key names (None when the row never moved)."""
    rows = held.values() if isinstance(held, dict) else (held or ())
    out = []
    for e in rows:
        if not isinstance(e, dict):
            continue
        evs = _row_events(str(e.get("key") or ""), events)
        out.append({**e, "last_log_at": max(evs) if evs else None})
    return out


def _bounds(queue: dict) -> dict:
    """[queue] lease bounds, falling back on the module defaults."""
    return {"max_renewals": int(_num(queue.get("lease_max_renewals"),
                                     DEFAULT_MAX_RENEWALS)),
            "max_age_hours": _num(queue.get("lease_max_age_hours"),
                                  DEFAULT_MAX_AGE_HOURS)}


def doctor_checks(settings, *, now=None, log_lines=None, scan=None,
                  held=None) -> list:
    """`agentflow doctor`'s ownership rows: the dry-run rollout evidence while
    `ownership_sweep_dry_run` is on, and the renewed-forever warnings."""
    from agentflow_loop import ownership_sweep
    queue = getattr(settings, "queue", None) or {}
    directives, scan_ok = _scan(settings, scan)
    events = _queue_stamps(directives)
    out = []
    if queue.get(ownership_sweep.FLAG) \
            and queue.get(ownership_sweep.DRY_FLAG, True):
        lines = log_lines if log_lines is not None else _tick_log_lines(settings)
        summary = summarize(lines, status_changes=events)
        out.append((True, f"ownership-sweep: dry-run {summary['beats']} beats, "
                          f"{summary['planned']} planned, "
                          f"{len(summary['false_positive_risk'])} risk"))
        if ready(summary):
            out.append((True, "ownership-sweep: ready-to-enable - "
                              f"{READY_BEATS} beats planned and released "
                              "nothing that moved; set "
                              "ownership_sweep_dry_run = false"))
    if not scan_ok:
        out.append((True, "lease-renewed-forever: queue scan unreadable - "
                          "row progress unmeasurable, check skipped"))
        return out
    rows = _enrich(_held(settings, held), events)
    for line in renewed_forever(rows, now or datetime.now(), **_bounds(queue)):
        out.append((False, line))
    return out


def _report_section(settings, now: datetime, *, held=None, scan=None) -> tuple:
    if settings is None:
        return ()
    directives, ok = _scan(settings, scan)
    if not ok:
        return ()
    bounds = _bounds(getattr(settings, "queue", None) or {})
    rows = _enrich(_held(settings, held), _queue_stamps(directives))
    return tuple(renewed_forever(rows, now or datetime.now(), **bounds))


def report_section(settings, now: datetime, *, held=None, scan=None) -> tuple:
    """The daily report's renewed-forever listing - report-only; () when the
    facts are unmeasurable, a seam raises, or nothing is over the bounds.
    A lease row it cannot read is never allowed to break the report build."""
    try:
        return _report_section(settings, now, held=held, scan=scan)
    except Exception:                                       # noqa: BLE001
        return ()
