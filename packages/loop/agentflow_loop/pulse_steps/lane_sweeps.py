"""The sweeps that ride the same tick - moved out of `queue.py`
verbatim (the 600-line architecture ratchet), so `queue.lane_sweeps` re-exports
it and `registry("lane_sweeps", ...)` / `queue_steps.lane_sweeps` callers are
unchanged.
"""

from __future__ import annotations

from datetime import datetime

from agentflow_loop import tick_watchdog
from agentflow_loop.pulse_steps import _log


def lane_sweeps(settings, deps, now: datetime) -> None:
    """The sweeps that ride the same tick: [verify_lane]/[verify]'s
    shared lane (spawned detached - see lane_spawn; skipped when [core] verify_lane
    gives it its own process), [queue] roadblock_sweep and
    [queue] failover, and the deterministic steward's merge/resync pass
    (spawned detached on its own interval - agentflow_loop.steward_spawn).
    A failure in any is a log line, never a lost tick."""
    # Two opt-ins share the one lane (and its one-suite-per-install lock):
    # [verify_lane] enabled scans Review branches; [verify]
    # accept_requests serves the shared request ledger (docs/VERIFY.md).
    lane_cfg = getattr(settings, "verify_lane", None) or {}
    from agentflow_loop import core_lane
    if not core_lane.owns(settings, "verify") and (lane_cfg.get("enabled") or
            (getattr(settings, "verify", None) or {}).get("accept_requests")):
        # Detached, never in-tick: a suite or a headless review held tick.lock
        # past the hard budget (2026-10-23). The worker takes the lane's own lock.
        try:
            from agentflow_loop import lane_spawn
            tick_watchdog.note_step("verify lane")
            review = bool(lane_cfg.get("enabled") and lane_cfg.get("review"))
            if lane_spawn.spawn(settings, review=review,
                                log=lambda line: _log(settings, line)):
                _log(settings, "verify-lane: worker spawned"
                               + (" (with review step)" if review else ""))
            if lane_spawn.spawn_fast(settings):
                _log(settings, "verify-lane: fast-lane worker spawned")
        except Exception as exc:                                       # noqa: BLE001
            _log(settings, f"verify-lane: raised {exc}")
    if (getattr(settings, "queue", None) or {}).get("roadblock_sweep"):
        try:
            from agentflow_loop import roadblocks
            swept = roadblocks.run_cause_fix_sweep(settings, deps, now=now)
            if swept.get("requeued"):
                _log(settings, f"roadblock-sweep: requeued {', '.join(swept['requeued'])}")
            if swept.get("needs_human"):
                _log(settings, f"roadblock-sweep: needs human: "
                               f"{', '.join(swept['needs_human'])}")
        except Exception as exc:                                       # noqa: BLE001
            _log(settings, f"roadblock-sweep: raised {exc}")
    if (getattr(settings, "queue", None) or {}).get("failover"):
        try:
            from agentflow_loop import failover
            failover.beat(settings)
        except Exception as exc:                                       # noqa: BLE001
            _log(settings, f"failover: raised {exc}")
    try:
        from agentflow_loop import steward_spawn
        if steward_spawn.spawn_due(settings, now):
            _log(settings, "steward: pass spawned")
    except Exception as exc:                                           # noqa: BLE001
        _log(settings, f"steward: spawn raised {exc}")

