"""The tick's work-generation steps: the policy-driven backlog refill, roadmap
propulsion, and the queue's own self-refill. All three turn declared intent
(the install's policy files and roadmaps) into Draft/Approved work; none of
them dispatches anything a human has not already authorised."""

from __future__ import annotations

import dataclasses
import json
from datetime import datetime

from agentflow_board.focus import order as focus_order

from agentflow_loop import propel, quality, refill, tick_watchdog
from agentflow_loop.pulse_steps import BACKLOG_PREFIX, _label, _log

#: The finder scan's own wall-clock share inside the tick (seconds). The scan
#: is local file walks - seconds in practice - so this only bounds a pathological
#: workspace; the repos it did not reach are scanned by the next pass.
BACKLOG_SCAN_BUDGET_S = 600.0


def backlog_pass(settings, deps, now: datetime, maint: dict, focus: set[str] = frozenset()) -> dict:
    """Start one piece of work the install's backlog_policy.yaml pre-authorises.

    The policy file IS the approval: a generated directive carries a Policy row the queue
    accepts in place of a human for Queued -> Approved and nothing else. A missing policy
    authorises nothing.
    """
    from agentflow_loop import backlog, direction_closure
    from directive_queue_mcp import queue_block

    policy = backlog.load_policy(settings.backlog_policy)
    # generate() walks policy.repos directly, not the protected-filtered directives, so a
    # protected repo listed in the policy file must be removed here or it gets scanned,
    # written into and approved.
    policy = dataclasses.replace(policy, repos=tuple(r for r in policy.repos if r not in settings.protected))
    policy = dataclasses.replace(policy, repos=tuple(focus_order(policy.repos, lambda r: r, focus)))
    bstate = backlog.BacklogState.load(settings.backlog_state)

    tripped = False
    for entry in maint.get("blocked", []):
        if BACKLOG_PREFIX in entry:
            tripped = bstate.record_failure(now, policy) or tripped
    if tripped:
        _log(settings, f"backlog: circuit breaker OPEN until {bstate.paused_until} after {bstate.failures} failures")

    try:
        directives = deps.directives()
    except Exception as exc:
        bstate.save(settings.backlog_state)
        return {"skipped": f"queue unavailable: {exc}"}

    open_auto = 0
    for d in directives:
        path = getattr(d, "path", None)
        status = _label(d)
        if path is not None and path.name.startswith(BACKLOG_PREFIX) and status in ("Approved", "In progress"):
            open_auto += 1
        if path is not None and path.name.startswith(BACKLOG_PREFIX) and status == "Review":
            bstate.record_success()

    # Retire the human-only Auto_missing-direction rows whose interview is done:
    # the finder stops filing them once all six answers exist, but nothing moved
    # the row already on disk (RFD_IT_Services_Site's sat Approved two weeks
    # after its last answer, 2026-10-10). policy.repos is already the
    # protected-filtered list; the write rides the narrow direction-answered
    # edge queue_block grants the policy actor.
    closed = direction_closure.close_answered(
        settings.workspace, policy.repos,
        supersede=lambda repo, f, exp, note: deps.service.set_status(
            repo, f, "Superseded", exp, actor=queue_block.POLICY_ACTOR, note=note),
        log=lambda line: _log(settings, line))
    for name in closed:
        _log(settings, f"backlog: superseded {name} (direction answered)")

    # Never a suite inline: a stale quality measurement is handed to ONE
    # detached `backlog measure` worker (heavy-test slot, bounded wait) and the
    # finders read the cache meanwhile. Run inline it held the tick silent for
    # 20+ minutes per pass on 2026-12-03 and liveness ended it every time.
    tick_watchdog.note_step("backlog: quality measurements")
    try:
        if backlog.stale_quality_jobs(settings.workspace, policy, settings.state_dir, now)                 and quality.spawn_worker(settings, log=lambda l: _log(settings, l)):
            _log(settings, "backlog: quality measurement worker spawned")
    except Exception as exc:                                         # noqa: BLE001
        _log(settings, f"backlog: quality measurement worker not started: {exc}")
    try:
        line = quality.format_status(
            backlog.quality_status(settings.workspace, policy, settings.state_dir, now))
        if line:
            _log(settings, line)
    except Exception:                                                # noqa: BLE001
        pass                      # visibility only; never a lost backlog pass
    tick_watchdog.note_step("backlog: generate")
    result = backlog.generate(settings.workspace, policy, bstate, now,
                              approve=deps.approve, open_runs=open_auto, log=lambda l: _log(settings, l),
                              state_dir=settings.state_dir, inline=False,
                              scan_budget_s=BACKLOG_SCAN_BUDGET_S)
    bstate.save(settings.backlog_state)
    if result.get("dispatched"):
        _log(settings, f"backlog: dispatched {result['dispatched']} ({result['auto']} of {result['found']} eligible)")
    return result


def propel_pass(settings, deps, now: datetime, notify_fn, devin_ok: bool,
                create: bool = True) -> None:
    """Roadmap propulsion ([propel] enabled): created/advanced directives are
    logged, nothing else is surfaced; a failure is a log line, never a lost tick.
    create=False is the flow level's status-sync prologue (Flow_Tail_Guarantee)."""
    if not (getattr(settings, "propel", None) or {}).get("enabled"):
        return
    try:
        propelled = propel.run(
            settings, now,
            propel.default_seams(settings, deps, notify_fn,
                                 dispatch_ok=devin_ok),
            **({} if create else {"create": False}))
        if propelled["created"] or propelled["advanced"]:
            _log(settings, f"propel: {json.dumps(propelled, default=str)[:600]}")
    except Exception as exc:                                        # noqa: BLE001
        _log(settings, f"propel pass failed: {exc}")


def refill_pass(settings, now: datetime, notify_fn):
    """The queue refills its own backlog: repos with declared intent and no
    active directive get a Draft stub. Draft is the ceiling - promotion
    stays a human decision, so this needs no budget gate. Returns
    refill.run's result for the tick's summary."""
    try:
        return refill.run(settings, now, seams={"notify": notify_fn})
    except Exception as exc:                                        # noqa: BLE001
        _log(settings, f"refill pass failed: {exc}")
        return None


def register_steps(registry) -> None:
    """Register this module's steps under the names run() has always used."""
    registry("backlog_pass", backlog_pass)
    registry("propel_pass", propel_pass)
    registry("refill_pass", refill_pass)
