"""The tick's rebalancer step (Queue_Row_Rebalancer_Directive §2.3).

A thin registration wrapper over agentflow_loop.row_rebalancer: the step runs
only when `[rebalance] enabled` is true and never raises - a broken pass is a
log line, never a lost tick.
"""

from __future__ import annotations

from datetime import datetime


def rebalance_pass(settings, deps, now: datetime) -> dict:
    """One rebalancer beat after the queue step; inert unless [rebalance] enabled."""
    try:
        from agentflow_loop import row_rebalancer
        return row_rebalancer.tick_pass(settings, deps, now)
    except Exception as exc:                                        # noqa: BLE001
        try:
            from agentflow_loop.pulse_steps import _log
            _log(settings, f"rebalance pass failed: {exc}")
        except Exception:                                           # noqa: BLE001
            pass
        return {"moved": [], "would_move": [], "errors": [str(exc)]}


def register_steps(registry) -> None:
    """Register this module's step under the name run() calls."""
    registry("rebalance_pass", rebalance_pass)
