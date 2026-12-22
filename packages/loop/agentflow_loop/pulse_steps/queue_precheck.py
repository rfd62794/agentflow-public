"""The review pre-check lane, split from queue.py for the file-size ratchet.

`_precheck_reviews` is the pulse-facing half of the detached review
pre-check (2026-09-25: a 30-minute inline check held tick.lock behind five
Approved directives): collect a finished worker's verdict, or spawn a worker
for what is still unchecked - a check command never runs inline here.
"""

from __future__ import annotations

from agentflow_loop import precheck
from agentflow_loop.pulse_steps import _log


def _precheck_reviews(settings, deps, found: list, state) -> list:
    """The pulse-facing half of a review pre-check: collect the verdict a detached
    worker wrote, or spawn a worker for what is still unchecked - a check command
    never runs inline here.

    A check can burn the whole [review] timeout_s (30 min default): on 2026-09-25
    one inline precheck held tick.lock past the pulse's horizon and five Approved
    directives waited behind it. The worker (`agentflow precheck-run`) does the
    waiting instead; this pass starts it and a later pass applies its verdict.
    A trigger with no verdict yet is neither written nor marked handled, so the
    next tick re-detects it and finds the result. A branch code proves broken is
    Blocked with the reason - no Claude run spent; anything uncertain still
    reaches Claude with the check's facts attached.
    """
    conf = getattr(settings, "review", None) or {}
    try:
        max_workers = max(1, int(conf.get("max_workers", 1)))
    except (TypeError, ValueError):
        max_workers = 1
    pid_alive = getattr(deps, "pid_alive", None)
    spawned = 0
    out = []
    for trig in found:
        if trig.get("kind") != "review":
            out.append(trig)
            continue
        try:
            verdict = precheck.collect(settings, trig)
            if verdict is None:
                if precheck.worker_running(settings, trig, pid_alive):
                    continue        # the detached check reports on a later pass
                live = precheck.live_workers(settings, pid_alive) + spawned
                if live >= max_workers:
                    continue        # at the worker cap; the next pass spawns it
                if precheck.spawn(settings, trig):
                    spawned += 1
                    _log(settings, f"precheck {trig.get('repo')}/{trig.get('file')}: worker spawned")
                    continue        # held for the next pass - not written, not handled
                trig["precheck"] = [f"precheck worker died {precheck.MAX_ATTEMPTS} times"]
                out.append(trig)    # out of retries: Claude reviews it
                continue
            precheck.clear(settings, trig)
        except Exception as exc:                                    # noqa: BLE001
            _log(settings, f"precheck {trig.get('repo')}/{trig.get('file')}: raised {exc}")
            out.append(trig)        # a broken pre-check never eats the trigger
            continue
        if verdict.kind != "block":
            trig["precheck"] = verdict.facts
            out.append(trig)
            continue
        result = deps.set_status(trig["repo"], trig["file"], "Blocked", "Review",
                                 note=f"pre-check: {verdict.reason}")
        if "error" in result:
            _log(settings, f"precheck {trig['repo']}/{trig['file']}: set_status failed: {result['error']}")
            out.append(trig)  # the queue refused; leave it for the Claude review as before
            continue
        state.handled.add(trig["key"])
        _log(settings, f"precheck {trig['repo']}/{trig['file']}: blocked - {verdict.reason}")
    return out
