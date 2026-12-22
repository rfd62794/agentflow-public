"""Is a `running` supervisor record backed by a live process or fresh logs?

D1 of the 2026-10-10 dead-agents slate: a Devin run record left in state
`running` when the OS took its watcher down used to read alive forever -
`liveness.devin_record_verdict` trusted the state field and never looked at
the pid, so the two runs the 09:11 shutdown killed sat In progress for hours.

Pure, like the rest of liveness: every collaborator is injected, so the tests
never see a real process table or log dir, and this module imports nothing
from devin_cli_mcp or directive_queue_mcp.
"""

from __future__ import annotations

from datetime import datetime

#: Grace on the start-time match: a legit run's process appears around the
#: record's writes; a process created after the record's last write is a
#: recycled pid, not the run.
PROC_STARTED_GRACE_S = 120


def _iso_epoch(text, fallback: float) -> float:
    """An ISO timestamp's epoch seconds; `fallback` when it does not parse."""
    try:
        return datetime.fromisoformat(str(text)).timestamp()
    except (TypeError, ValueError):
        return fallback


def running_record_alive(record, *, now, minutes, pid_check, proc_started_of,
                         log_fresh) -> tuple[bool, str]:
    """Alive only while the run can still be pointed at:

    (a) `pid_check(record.pid)` and the live process was created no later than
        `record.last_activity` + PROC_STARTED_GRACE_S - a younger process is a
        recycled pid; or
    (b) `log_fresh()` - the dispatch log or a resume log moved inside `minutes`.

    Collaborators fail soft like the rest of liveness: a raising one removes
    its own evidence and the verdict still lands - stale, never an exception.
    """
    pid = getattr(record, "pid", None)
    try:
        if pid and pid_check(pid):
            started = proc_started_of(pid)
            last_write = _iso_epoch(
                getattr(record, "last_activity", None),
                _iso_epoch(getattr(record, "started", None),
                           now.timestamp() if isinstance(now, datetime)
                           else float(now)))
            if started is not None and started <= last_write + PROC_STARTED_GRACE_S:
                return True, f"supervisor-owned {record.session_id} is running"
    except Exception:                                                    # noqa: BLE001
        pass
    try:
        if log_fresh():
            return True, (f"supervisor-owned {record.session_id} is running; "
                          f"a log moved inside {minutes}m")
    except Exception:                                                    # noqa: BLE001
        pass
    return False, (f"supervisor record stale: state running but pid {pid} is "
                   "gone and the logs are silent")
