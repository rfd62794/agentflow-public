"""The tick's log lines for one queue_maintenance pass."""

from __future__ import annotations

from datetime import datetime

from agentflow_loop import detect
from agentflow_loop.pulse_steps import _log

TRIAGE_DAYS = 7


def report_maintenance(settings, maint: dict) -> None:
    """The tick's log lines for one queue_maintenance pass: every error, then
    each non-empty action list in the order the beat report reads them."""
    for line in maint["errors"]:
        _log(settings, line)
    for line in maint.get("merge_unknown", []):
        _log(settings, line)
    if maint["held"]:
        _log(settings, f"queue maintenance: held={maint['held']}")
    if maint["blocked"] or maint["dispatched"]:
        _log(settings, f"queue maintenance: blocked={maint['blocked']} dispatched={maint['dispatched']}")
    if maint.get("deferred_rows") or maint.get("deferred"):
        _log(settings, f"queue maintenance: deferred rows={maint.get('deferred_rows')} "
                       f"sweeps={maint.get('deferred')}")
    if maint.get("surfaced"):
        _log(settings, f"queue maintenance: surfaced={maint['surfaced']}")
    if maint.get("requeued"):
        _log(settings, f"queue maintenance: requeued={maint['requeued']}")
    auto_report = (maint.get("auto_approve") or {}).get("report")
    if auto_report:
        _log(settings, f"queue maintenance: {auto_report}")
    if maint.get("killed") or maint.get("escalated"):
        _log(settings, f"smart-kill: killed={maint.get('killed')} escalated={maint.get('escalated')}")
    if maint.get("branches_deleted") or maint.get("pruned"):
        _log(settings, f"branch-reap: deleted={maint.get('branches_deleted')} "
                       f"pruned={maint.get('pruned')} "
                       f"kept={len(maint.get('branches_kept') or ())}")


def detect_triggers(settings, deps, state, now: datetime, ok) -> list:
    """The tick's trigger scan: reviews due, exited runs, stale triage rows and
    (opt-in) memory triage - detect.*'s union in its standing order."""
    directives = deps.directives()
    last_runs = deps.last_runs()
    found = (detect.review(directives, state.handled, settings.workspace, now, ok, head=deps.head)
             + detect.exited(directives, last_runs, deps.pid_alive, state.handled, now, ok,
                            state_dir=getattr(settings, "state_dir", None))
             + detect.triage(directives, state.handled, now, ok, TRIAGE_DAYS))
    if settings.memory_triage:
        found += detect.memory(state.handled, now, ok)
    return found
