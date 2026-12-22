"""Doctor rows for free-ramp probation.

The rows are informational only: probation is a safety ratchet, not a broken
install. Each row names the workload and either its remaining days plus the
measured window precision, or the owner pin freezing it.
"""

from __future__ import annotations

from datetime import datetime

from agentflow_free import outcomes
from agentflow_loop import free_ramp, free_ramp_probation


def checks(settings, now: datetime | None = None) -> list[tuple[bool, str]]:
    """One informational row per workload carrying an active probation clock.
    A pinned workload (live or shadow) gets a row naming the owner's pin,
    stamped or not; no pin and no active probation anywhere means no rows."""
    now = now or datetime.now()
    cfg = free_ramp.ramp_cfg(settings)
    state = free_ramp._load_state(settings)
    workloads = state.get("workloads") or {}
    path = free_ramp._outcomes_path(settings)
    rows = []
    for name in free_ramp.WORKLOADS:
        pin = free_ramp_probation.pin_for(cfg, name)
        if pin:
            word = "live" if pin == free_ramp_probation.PIN_LIVE else "shadow"
            rows.append((True, f"free ramp probation: {name} pinned {word} (owner)"))
            continue
        entry = workloads.get(name)
        if not isinstance(entry, dict) or not entry.get("probation_started"):
            continue
        if not free_ramp_probation.in_probation(entry, now):
            continue
        resolved = outcomes.resolved(path, name) if path else []
        score, samples = free_ramp.precision(resolved, int(cfg["window"]))
        left = free_ramp_probation.days_left(entry, now)
        rows.append((True, (f"free ramp probation: {name} {left} days left "
                            f"(precision {score:.2f} over {samples})")))
    return rows
