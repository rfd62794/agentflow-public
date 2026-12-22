"""One unattended tick: preflight, keep the queue honest, find work, run it headless, report.

Step 3 of `docs/superpowers/specs/2026-09-24-layered-architecture.md`: the
per-tick work lives in `agentflow_loop.pulse_steps` - one module per step, a
name-keyed registry built once at import - and `run()` below is only the
orchestration: the lock, then the registered steps by name in the order the
monolith always ran them. `apply_reply`, `numbered_decisions` and
`decisions_text` keep their public home here and delegate to the decisions
step module.
"""

from __future__ import annotations

import json
from datetime import datetime

from directive_queue_mcp.config import human_actor

from agentflow_loop import accounts, hardware_alerts, inbox, messages, \
    plugins, pulse_steps
from agentflow_loop import state as st, tick_watchdog
from agentflow_loop.messages import Message
from agentflow_loop.pulse_steps import _log, _resident_alive, scoped_deps
from agentflow_loop.pulse_steps import decisions as _decision_steps
from agentflow_loop.pulse_steps.pacing import RATE_FACTOR_STEP

PROCESSING_STALE_MIN = 60    # a claimed trigger this old is re-queued once, then run headless

# The queue's Robert-at-a-keyboard actor. `agentflow decide` is typed by Robert at the machine.
# install-scoped (robert-claude-tower/-laptop) so the log names the install that ran it.
CLI_ACTOR = human_actor("robert-claude")


def run_step(name: str, *args, **kwargs):
    """Call step `name` from the registry - except this module's own attribute
    wins, so `tick.<step>` monkeypatching works exactly as it did when the
    steps lived here. Each call is also a heartbeat step boundary: the
    watchdog's "tick hung Ns in step X" names the last name passed here."""
    tick_watchdog.note_step(name)
    return (globals()[name] if name in globals() else pulse_steps.REGISTRY[name])(*args, **kwargs)


def __getattr__(name: str):
    """Re-export the moved step functions, helpers and constants as `tick.<name>`
    (PEP 562): pulse.py, levels.py, overseer, queue_bookkeeping, headless_death
    and the tests still reach them here until the surfaces step removes the shim."""
    for mod in pulse_steps.STEP_MODULES + (pulse_steps,):
        try:
            return getattr(mod, name)
        except AttributeError:
            continue
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def run(settings, now: datetime | None = None, *, deps=None, notifier=None,
        check_accounts=accounts.check_all, check_ram=None, check_budget=None,
        wake_usage=None) -> dict:
    now = now or datetime.now()
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    stale_lock_s = int(getattr(getattr(settings, "pulse", None), "stale_lock_s", 900) or 900)
    # A live holder still beating inside its own watchdog budget is a
    # progressing tick - the lock's mtime age alone must never steal it.
    if tick_watchdog.holder_progressing(settings):
        return {"skipped": "another tick is running"}
    if not st.acquire_lock(settings.lock_file, stale_after_s=stale_lock_s):
        return {"skipped": "another tick is running"}
    wd = tick_watchdog.Watchdog(
        settings,
        hard_budget_s=getattr(getattr(settings, "pulse", None), "tick_hard_budget_s", 2400))
    try:
        wd.start()                          # inside try: a start failure must not leak the lock
        tick_watchdog.note_step("notifier build")
        if notifier is None:
            notifier = plugins.build_notifier(settings)

        def notify_fn(text: str, urgent: bool = False, message: Message | None = None) -> str:
            if message is not None:
                return messages.deliver(notifier.notify, message, urgent=urgent)
            return notifier.notify(text, urgent=urgent)

        # Accounts, resources, budget: the three go/no-go gates in their
        # standing order, with the budget picture captured for the AIMD signals.
        pre = run_step("preflight", settings, now, notify_fn,
                       check_accounts, check_ram, check_budget)
        if pre["skipped"] is not None:
            return {"skipped": pre["skipped"]}
        claude_ok, devin_ok = pre["claude_ok"], pre["devin_ok"]
        if not (claude_ok and devin_ok):
            _log(settings, f"budget: claude {'ok' if claude_ok else 'paused'}, devin {'ok' if devin_ok else 'paused'}")

        error = None
        tick_watchdog.note_step("deps build")
        if deps is None:
            try:
                from agentflow_loop import deps as deps_mod
                deps = deps_mod.default(settings, plugins.build(settings.ledger, settings))
            except Exception as exc:
                _log(settings, f"queue unavailable: {exc}")
                error = str(exc)
        if deps is not None:
            deps = scoped_deps(settings, deps)

        tick_watchdog.note_step("state load")
        state = st.load(settings.state_file)
        st.roll_day(state, now)
        run_step("_refill_bucket", state, settings.limits, now)
        # AIMD decrease signals from the budget reader: a NEW billing-phrased
        # claude/devin Limit halves the refill rate (and this tick is not clean).
        clean_tick = True
        for agent in run_step("_limit_signals", state, pre["budget_picture"], now,
                              settings.state_dir / "wake-minutes.jsonl"):
            run_step("_halve_rate", state, settings, f"{agent} limit hit")
            clean_tick = False
        # A finished trigger keeps its key in `handled` even when its run failed, so a
        # systemic failure (the 2026-09-20 dead API key) would never be retried. Dropping
        # the failed keys lets this tick re-detect them; each retry still spends a wake.
        tick_watchdog.note_step("inbox sweep")
        state.handled -= inbox.failed_keys(settings.done)

        for path in inbox.stuck(settings.processing, now, PROCESSING_STALE_MIN):
            inbox.move(path, settings.inbox)

        written, running, lane_ok = 0, 0, True
        if deps is not None:
            # A lane step that raises is recorded and the tick goes on: the cheap
            # tail below (inbox drain, decisions, board, housekeeping, propulsion)
            # must run even when the dispatch lane was cut short - the lane is the
            # only part of a tick that touches repos and suites.
            try:
                lane = run_step("dispatch_lane", settings, deps, state, now,
                                devin_ok=devin_ok, claude_ok=claude_ok,
                                notify_fn=notify_fn, wake_usage=wake_usage)
                written, running = lane["written"], lane["running"]
                error = lane["error"] or error
                clean_tick = clean_tick and lane["clean"]
            except Exception as exc:
                _log(settings, f"dispatch lane failed: {exc}; continuing to the tail")
                error = f"dispatch lane failed: {exc}"
                clean_tick = False
                # The queue state this tick could not read is unknown: the tail
                # below stays conservative - no new slots assumed free (subtask
                # gate reads `running`) and no creating/approving propulsion.
                lane_ok = False
                running = hardware_alerts.agent_cap(settings, now)
            try:
                run_step("rebalance_pass", settings, deps, now)
            except Exception as exc:
                _log(settings, f"rebalance pass failed: {exc}")

        tick_watchdog.note_step("state save")
        st.save(state, settings.state_file)   # persist handled/wakes before anything that can fail below

        tick_watchdog.note_step("resident check")
        resident_up = _resident_alive(settings, now)
        headless, refill_result = 0, None
        if deps is not None:
            headless, clean_runs, clean_tick = run_step(
                "drain_inbox", settings, deps, state, now, notify_fn,
                claude_ok, resident_up, clean_tick)
            # AIMD additive increase: a clean tick with >=1 completed run recovers
            # the refill rate one step toward full speed.
            if clean_runs and clean_tick:
                state.rate_factor = min(1.0, state.rate_factor + RATE_FACTOR_STEP)
            try:
                run_step("decisions_pass", settings, deps, now, notify_fn)
            except Exception as exc:
                _log(settings, f"decisions pass failed: {exc}")
            for tail_step, tail_args in (("board_pass", (notify_fn,)),
                                         ("daily_housekeeping", (notify_fn, claude_ok)),
                                         ("propel_pass", (notify_fn, devin_ok and lane_ok))):
                try:
                    run_step(tail_step, settings, deps, now, *tail_args)
                except Exception as exc:
                    _log(settings, f"{tail_step} failed: {exc}")
            # Declared sub-task children (sub-tasks spec S8): same boundary as
            # the backlog pass — approving a child dispatches its run.
            if devin_ok and running < hardware_alerts.agent_cap(settings, now):
                try:
                    subs = run_step("subtask_pass", settings, deps, now)
                    if subs["approved"]:
                        _log(settings, f"subtasks: {json.dumps(subs, default=str)[:600]}")
                except Exception as exc:
                    _log(settings, f"subtask pass failed: {exc}")
            # Computed `## Sub-tasks` (Directive_Decomposer), then the Monday
            # order supersede (work-prioritization spec §8): pure bookkeeping —
            # they dispatch nothing, so no devin_ok/running gate applies.
            try:
                dec = run_step("decompose_pass", settings, deps, now)
                if dec["applied"]:
                    _log(settings, f"decompose: {json.dumps(dec, default=str)[:600]}")
            except Exception as exc:
                _log(settings, f"decompose pass failed: {exc}")
            try:
                sup = run_step("order_supersede_pass", settings, deps, now)
                if sup["superseded"]:
                    _log(settings, f"order supersede: {json.dumps(sup, default=str)[:600]}")
            except Exception as exc:
                _log(settings, f"order supersede pass failed: {exc}")
            # The queue refills its own backlog: repos with declared intent and no
            # active directive get a Draft stub. Draft is the ceiling - promotion
            # stays a human decision, so this needs no budget gate.
            refill_result = run_step("refill_pass", settings, now, notify_fn)
        tick_watchdog.note_step("state save")
        st.save(state, settings.state_file)
        tick_watchdog.note_step("tick summary")
        summary = {"written": written, "headless": headless, "wakes_today": state.wakes, "resident": resident_up}
        if refill_result and refill_result.get("findings"):
            summary["refill"] = refill_result["findings"]
        if error:
            summary["error"] = error
        _log(settings, f"tick {json.dumps(summary)}")
        return summary
    finally:
        wd.stop()
        st.release_lock(settings.lock_file)


def apply_reply(settings, text: str, *, deps=None, actor: str = CLI_ACTOR) -> str:
    """`agentflow decide`: apply a digest reply such as 'retry 3' or 'drop 1,2'."""
    return _decision_steps.apply_reply(settings, text, deps=deps, actor=actor)


def numbered_decisions(settings, *, deps=None, write: bool = True) -> list:
    """The numbered decisions list every surface shares (digest, chat, `approve N`,
    the TUI). write=False computes the same numbering without persisting
    decisions.json - `agentflow health`'s read-only call."""
    return _decision_steps.numbered_decisions(settings, deps=deps, write=write)


def decisions_text(settings, *, deps=None) -> str:
    """`agentflow decisions`: what is waiting on Robert right now, numbered for `decide`."""
    return _decision_steps.decisions_text(settings, deps=deps)
