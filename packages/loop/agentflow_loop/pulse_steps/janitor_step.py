"""The queue lane's janitor sub-budget (Janitor_Pass_Progress_And_Row_Hardstop
item 2), split out of queue.py for the size ratchet - behaviour unchanged.
queue.py re-exports JANITOR_STEP_BUDGET_S."""

from __future__ import annotations

#: The janitor sweep's sub-budget inside the queue lane's share: ~200 s - the
#: flow level's ~420 s hard stop minus the watch step's bound and the
#: queue-push reserve. The smaller of this and the lane's remaining share is
#: the pass's cap, so it can never starve its sibling units or trip the
#: level's stop no matter how [janitor] pass_budget_s is set.
JANITOR_STEP_BUDGET_S = 200.0


def janitor_share(budget_s: float | None, elapsed_s: float) -> float:
    """The janitor pass's cap: JANITOR_STEP_BUDGET_S, or the lane's remaining
    share (budget_s - elapsed_s, floored at 0) when that is smaller; the
    constant alone when the lane has no budget."""
    share = JANITOR_STEP_BUDGET_S
    if budget_s is not None:
        share = max(0.0, min(share, budget_s - elapsed_s))
    return share


def guarded(settings, fn):
    """(True, fn()) under the install's one-janitor-pass lock, or (False, None)
    when another pass holds it. The tick and the janitor lane both run through
    here, so in the handover window (a lane starting under a tick pass, or a tick
    falling back while the lane's pass is winding down) the second one steps
    aside; the OS frees the lock when its holder dies."""
    import os
    from pathlib import Path
    from agentflow_loop import os_file_lock
    path = Path(settings.state_dir) / "janitor-pass.lock"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return True, fn()                   # cannot lock: today's behaviour
    if not os_file_lock.try_lock(fd):
        os.close(fd)
        return False, None
    try:
        return True, fn()
    finally:
        os_file_lock.unlock(fd)
        os.close(fd)


def run(settings, now, budget_s: float | None, elapsed_s: float) -> bool:
    """The tick's janitor sweep. False (nothing run) when `[core] janitor_lane` is
    on and its lane process is alive (core_lane.owns), or a pass is already running;
    otherwise exactly the call the tick always made."""
    from agentflow_loop import core_lane, janitor
    if core_lane.owns(settings, "janitor"):
        return False
    return guarded(settings, lambda: janitor.janitor_pass(
        settings, now, dry_run=None, budget_s=janitor_share(budget_s, elapsed_s)))[0]
