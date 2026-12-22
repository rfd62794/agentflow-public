"""The request path's suite run, under the heavy-test slot (split out of
verify_lane_requests.py on the size ratchet).

The slot is taken BEFORE the started marker, the RAM watcher and the clock
(the scan path's order): the marker's limit_s is the suite's own ceiling, so a
slot wait inside it would let the overdue sweep cut a lane that is only
waiting, and a wait must never read as a starved or timed-out run. A slot that
never frees is a `queue_timeout` report - a non-verdict the caller requeues.
A fast-class run (`heavy=False`: verify_fast_lane serves it) never takes the
heavy slot; its suite seam takes a fast slot inside verify() instead.
"""

from __future__ import annotations

import contextlib
import threading
import time

from agentflow_loop import heavy_test_slot, verify_lane_started


def run_slotted(seams, settings, state_dir, repo_root, req, *, branch, sha, base,
                cmd, tier, free, stop, samples, watch, heavy=True):
    """(rep, marker, t0, watcher): the pinned verify under the slot. `samples`
    is reset to the free RAM at the moment the slot is held (the watcher starts
    then), so other suites' RAM is never charged to this run; with a
    queue_timeout report and no marker or watcher when the slot never frees."""
    from agentflow_loop import verify as verify_mod, verify_lane
    marker, t0, holder = None, time.monotonic(), {}
    try:
        gate = heavy_test_slot.slot(
            "verify-lane", settings=settings, state_dir=state_dir,
            hold_limit_s=verify_lane_started.run_limit_s(repo_root, settings, tier),
            log=lambda line: verify_lane._lane_log(seams, settings, line)) \
            if heavy else contextlib.nullcontext()
        with gate:
            samples[:] = [float(free())]
            holder["watcher"] = threading.Thread(
                target=watch, args=(free, stop, samples), daemon=True)
            holder["watcher"].start()
            marker = verify_lane_started.begin(
                seams, settings, getattr(settings, "state_dir", None),
                repo_root, req["repo"], branch, sha, tier=tier)
            t0 = time.monotonic()
            rep = verify_lane_started.run_guarded(
                lambda: verify_lane._run_verify(
                    seams, repo_root, branch, base, cmd, tier, expected_sha=sha,
                    force_full=req.get("tier_mode") == "force-full"),
                branch, sha)
    except heavy_test_slot.HeavySlotTimeout as exc:
        rep = verify_mod.Report(
            branch=branch, head=sha, safe=False, queue_timeout=True,
            reasons=[f"timeout (queue wait): {type(exc).__name__}: {exc}"])
    return rep, marker, t0, holder.get("watcher")
