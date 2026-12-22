"""Start the verify lane (and review step) as a detached worker, never in-tick.

A lane pass is a whole test suite (up to 5400 s) and the review step a headless
reviewer; run inline from `queue.lane_sweeps` they held tick.lock for 40+ min on
2026-10-23 (tower-b: pid 34112 past its 2400 s hard budget), so seven
Approved directives could not dispatch ("another tick is running").

The lane already has its own single-flight lock (`verify_lane.try_lock`, the
one-suite-per-install QueueLock). The tick only probes it: free -> spawn
`agentflow verify-lane [--review]` detached (levels._spawn_tick, the launcher
the precheck worker uses) and return at once; held -> a worker is already
running, so skip. The worker takes the lock itself.
"""

from __future__ import annotations


def spawn(settings, *, review: bool, spawn_fn=None, probe=None,
          free_ram=None, log=None) -> bool:
    """True when a worker was started; False when the lane is busy, the free
    RAM is under the heavy floor, or the launch failed."""
    from agentflow_loop import heavy_gate, verify_lane
    state_dir = settings.state_dir
    holder = getattr(settings, "name", "") or "verify-lane"
    if probe is None:
        def probe() -> bool:
            if not verify_lane.try_lock(state_dir, holder):
                return False
            verify_lane.release_lock(state_dir, holder)
            return True
    try:
        if not probe():
            return False                    # a lane worker holds the lock
    except Exception:                                                   # noqa: BLE001
        pass                                # unknown: the worker's own lock decides
    if not heavy_gate.ram_ok(settings, log=log or (lambda line: None),
                             free_ram=free_ram):
        return False                        # under the heavy floor: do not spawn
    if spawn_fn is None:
        from agentflow_loop import levels
        spawn_fn = levels._spawn_tick
    args = ("verify-lane", "--review") if review else ("verify-lane",)
    spawn_fn(args)
    return True


def spawn_fast(settings, *, spawn_fn=None, probe=None) -> bool:
    """Start `agentflow verify-lane --fast` detached, independently of the
    heavy worker: only with [verify.fast_lane] enabled and its own lock
    (verify_fast_lane.FAST_LOCK) free. The worker re-checks every brake."""
    from agentflow_loop import verify_fast_lane, verify_lane
    if not verify_lane._accepts_requests(settings) \
            or not verify_fast_lane.config_of(settings)["enabled"]:
        return False
    if probe is None:
        def probe() -> bool:
            lock = verify_lane._LaneLock(settings.state_dir,
                                         name=verify_fast_lane.FAST_LOCK)
            if not lock.try_acquire():
                return False
            lock.release()
            return True
    try:
        if not probe():
            return False
    except Exception:                                                   # noqa: BLE001
        pass
    if spawn_fn is None:
        from agentflow_loop import levels
        spawn_fn = levels._spawn_tick
    spawn_fn(("verify-lane", "--fast"))
    return True
