"""The tick's wake-pacing step: the token-bucket + AIMD cluster and the wake
pipeline it feeds - gate computation, trigger admission, dispatch feedback and
the headless drain whose outcomes pace the next wakes.

The ten helpers (`_is_auto` .. `_run_outcome`) moved here verbatim from
`tick.py` (layered-architecture step 3); `wake_gate`, `admit_wakes`,
`dispatch_feedback` and `drain_inbox` are the same code pulled out of `run()`'s
body so the runner reads as step calls in order.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from pathlib import Path

from agentflow_board.focus import order as focus_order

from agentflow_loop import hardware_alerts, inbox, messages, spend, \
    state as st, tick_watchdog
from agentflow_loop.messages import Message
from agentflow_loop.pulse_steps import BACKLOG_PREFIX, _log, _run_headless

FALLBACK_AFTER_MIN = 25      # an unclaimed trigger this old is run headless
FALLBACK_BUDGET_S = 20 * 60  # stop starting headless runs after this much time in one tick
# 2026-11-23's starved-tick incident had one row redispatch burn ~12 minutes before
# the verify lane or the next Approved dispatch was reached. The full tick now gives
# queue maintenance the same hard wall-clock slice the flow level uses; the persistent
# queue cursor resumes the ring next pass, so a slow row can never hold the lane hostage.
TICK_QUEUE_BUDGET_S = 600.0


def _queue_slice_state(state) -> dict:
    """The tick state's durable flow-slice measurements as flow_slices expects them."""
    budget = getattr(state, "flow_budget", None)
    if not isinstance(budget, dict):
        budget = {}
        try:
            state.flow_budget = budget
        except (AttributeError, TypeError):
            pass
    return {"flow_budget": budget}


def _tick_queue_budget(settings) -> float:
    """[pulse] tick_queue_budget_s, with the constant as the pre-config answer."""
    pulse = getattr(settings, "pulse", None)
    try:
        return float(getattr(pulse, "tick_queue_budget_s", TICK_QUEUE_BUDGET_S)
                     or TICK_QUEUE_BUDGET_S)
    except (TypeError, ValueError):
        return TICK_QUEUE_BUDGET_S


def _queue_slices(settings, state) -> dict:
    """Live slice config for the full tick's queue lane, reusing the flow level's
    worker registry so an abandoned row is tracked instead of retried in parallel."""
    from agentflow_loop import levels
    pulse = getattr(settings, "pulse", None)
    return {"mode": "live", "state": _queue_slice_state(state), "spawn": None,
            "skip_sweeps": set(),
            "max_orphans": max(1, int(getattr(pulse, "flow_max_orphans", 2) or 2)),
            "live_steps": levels._LIVE_STEPS, "alive": levels._worker_alive}

# Smart queue pacing (token bucket + AIMD). The bucket holds wake-minutes; the
# rate_factor scales the daily refill between a floor and full speed.
RATE_FACTOR_FLOOR = 0.25     # multiplicative decrease never goes below this
RATE_FACTOR_STEP = 0.1       # additive increase per clean tick with >=1 completed run
COOLDOWN_MINUTES = 60        # circuit-breaker pause after 3 consecutive run failures


def _is_auto(trig: dict) -> bool:
    """A wake the backlog generator found is recognisable on sight: the policy writes Auto_*.md."""
    return str(trig.get("file") or "").startswith(BACKLOG_PREFIX)


def _wake_pools(limits) -> tuple[str, ...]:
    """The measured pools [limits] wake_pool puts behind the bucket and the
    minutes_today hard cap: "devin" and "claude" are single-pool; "either"
    watches both so the tighter one gates."""
    pool = getattr(limits, "wake_pool", "devin") or "devin"
    if pool == "either":
        return ("devin", "claude")
    return ("claude",) if pool == "claude" else ("devin",)


def _wake_usage(settings, now: datetime) -> dict | None:
    """The wake-minute pool's usage for the day so far (runs_today, minutes_today, ...).

    Two measured pools feed it: devin dispatch minutes from the [budget] reader
    and this install's claude wake ledger (state_dir/wake-minutes.jsonl -
    headless wakes never reach runs.jsonl). [limits] wake_pool picks what
    minutes_today reports: "devin" sums both - the pre-selector behaviour, one
    pool that sees every kind of unattended run; "claude" is the ledger alone;
    "either" is the tighter of the two pools, each counted on its own.

    None when the install measures no budget: without a [budget] section there is no
    minutes source, and the wake gate stays count-only - exactly the pre-minutes
    behaviour for an install that never configures minutes."""
    if not getattr(settings, "budget", None):
        return None
    from agentflow_budget import devin as budget_devin
    from agentflow_budget import wakes as budget_wakes
    cfg = spend.cfg(settings)
    seams = spend._seams()
    usage = budget_devin.usage(cfg["devin_runs_file"], now, seams.pid_alive, seams.log_mtime)
    devin_minutes = float(usage.get("minutes_today") or 0.0)
    claude_minutes = budget_wakes.minutes_today(
        settings.state_dir / "wake-minutes.jsonl", now)
    pools = _wake_pools(getattr(settings, "limits", None))
    if pools == ("claude",):
        usage["minutes_today"] = claude_minutes
    elif pools == ("devin", "claude"):
        usage["minutes_today"] = max(devin_minutes, claude_minutes)
    else:
        usage["minutes_today"] = devin_minutes + claude_minutes
    return usage


def _cap_message(limits, wakes: int, minutes: float | None, minutes_hit: bool,
                 minute_cap: float | None = None) -> str:
    """The once-a-day cap notice names the dimension that tripped and shows both numbers."""
    if minutes is None:
        return (f"AgentFlow reached today's cap of {limits.max_wakes_per_day} headless runs; "
                "the rest waits until tomorrow.")
    which = "wake-minutes ceiling" if minutes_hit else "wake-count backstop"
    cap = limits.max_wake_minutes_per_day if minute_cap is None else minute_cap
    return (f"AgentFlow reached today's cap ({which} tripped): {wakes} wakes, "
            f"{minutes:g} of {cap:g} wake-minutes used; "
            "the rest waits until tomorrow.")


def _wake_burst(limits) -> float:
    """Bucket capacity in wake-minutes. Unset -> the whole daily budget: a bucket
    as big as the day degenerates to the flat cliff (opt-out)."""
    burst = limits.wake_burst_minutes
    return float(limits.max_wake_minutes_per_day if burst is None else burst)


def _refill_bucket(state, limits, now: datetime) -> None:
    """Advance the token bucket to `now`: elapsed wall minutes refill at the
    AIMD-scaled daily rate, clamped at burst capacity. First sighting starts
    full. pace_notified clears whenever a wake could be admitted again, so the
    NEXT depletion gets its one announcement."""
    burst = _wake_burst(limits)
    if burst <= 0:
        return
    try:
        last = datetime.fromisoformat(state.bucket_at) if state.bucket_at else None
    except (TypeError, ValueError):
        last = None
    if last is None:
        state.wake_bucket, state.bucket_at = burst, now.isoformat()
    else:
        try:
            elapsed = max(0.0, (now - last).total_seconds() / 60)
        except TypeError:                        # naive/aware mix: re-stamp, keep the bucket
            elapsed, state.bucket_at = 0.0, now.isoformat()
        if elapsed > 0:
            factor = min(1.0, max(RATE_FACTOR_FLOOR, state.rate_factor))
            rate = limits.max_wake_minutes_per_day / 1440.0 * factor
            state.wake_bucket = min(burst, state.wake_bucket + elapsed * rate)
            state.bucket_at = now.isoformat()
    if state.wake_bucket >= limits.wake_cost_minutes:
        state.pace_notified = False


def _halve_rate(state, settings, why: str) -> None:
    state.rate_factor = max(RATE_FACTOR_FLOOR, state.rate_factor * 0.5)
    _log(settings, f"pacing: {why} - wake refill rate_factor {state.rate_factor:.2f}")


def _limit_signals(state, picture: dict, now: datetime, wake_file=None) -> list[str]:
    """Newly fired billing Limits in the budget picture, one entry per agent.

    Deduped on (reason, back_at) per agent: a limit that persists for hours is
    one event, not a fresh halving every tick. The mark clears when the agent is
    ok again, so the next limit - even an identical-looking one - still counts.
    A devin limit also records the day's measured capacity for self-calibration
    (see spend.observed_capacity), but only when its source is a genuine
    runtime notice. A claude limit gets the claude pool's version of the same:
    the wake ledger's minutes at the hit, the only claude-pool minutes source -
    interactive use is deliberately unmeasured (spec B2). A ledger reading of 0
    is no capacity observation, so nothing is recorded."""
    from agentflow_budget import wakes as budget_wakes
    fired = []
    for row in (picture or {}).get("agents", []):
        agent = str(row.get("agent") or "")
        if agent not in ("claude", "devin"):
            continue
        if row.get("ok", True):
            state.limit_mark.pop(agent, None)
            continue
        reason = str(row.get("reason") or "")
        if "limit hit" not in reason:
            continue
        sig = f"{reason}|{row.get('back_at')}"
        if state.limit_mark.get(agent) == sig:
            continue
        state.limit_mark[agent] = sig
        fired.append(agent)
        if agent == "devin":
            limit_source = str(row.get("limit_source") or "")
            if limit_source in ("error", "runtime"):
                state.observed_capacity = {"at": now.isoformat(),
                                           "minutes": float(row.get("minutes_today") or 0.0),
                                           "runs": int(row.get("runs_today") or 0),
                                           "source": limit_source}
        elif wake_file is not None:
            try:
                # now may be naive; the ledger's started stamps read back aware.
                minutes = budget_wakes.minutes_today(Path(wake_file), now.astimezone())
            except Exception:                                # noqa: BLE001
                minutes = 0.0
            if minutes > 0:
                state.observed_capacity_claude = {"at": now.isoformat(),
                                                  "minutes": minutes,
                                                  "source": "wake-ledger"}
    return fired


def _pacing_message(limits, state) -> str:
    """An empty bucket is a wait, not a stop: say when the next wake is due."""
    factor = min(1.0, max(RATE_FACTOR_FLOOR, state.rate_factor))
    rate = limits.max_wake_minutes_per_day / 1440.0 * factor
    if rate <= 0:
        return ("AgentFlow is pacing wakes: the wake-minute bucket is empty and the "
                "daily refill is 0 - check max_wake_minutes_per_day.")
    short = max(0.0, limits.wake_cost_minutes - state.wake_bucket)
    wait = int(short / rate + 0.999)         # ceil without importing math for one call
    return f"AgentFlow is pacing wakes - next wake in ~{wait} min."


def _cooling_down(state, now: datetime) -> bool:
    """Circuit breaker: no new wakes until cooldown_until. Unparseable fails open."""
    try:
        return bool(state.cooldown_until) and now < datetime.fromisoformat(state.cooldown_until)
    except (TypeError, ValueError):
        return False


def _run_outcome(state, outcome: str | None, now: datetime, settings) -> None:
    """AIMD feedback from one spawned run (headless wake or refused dispatch).

    A clean run breaks the failure streak. A limit/auth death halves the refill
    rate; three consecutive failures of any kind halve it AND open the circuit
    breaker - the loop keeps finding work but writes no new wakes until
    cooldown_until."""
    if outcome == "ok":
        state.fail_streak = 0
        return
    state.fail_streak += 1
    if outcome in ("usage-limit", "auth"):
        _halve_rate(state, settings, f"run died on {outcome}")
    if state.fail_streak >= 3:
        _halve_rate(state, settings, "3 consecutive run failures")
        state.cooldown_until = (now + timedelta(minutes=COOLDOWN_MINUTES)).isoformat()
        state.fail_streak = 0
        _log(settings, f"pacing: circuit breaker open until {state.cooldown_until}")


def _blocked_run_failures(maint: dict) -> int:
    """Launched-run failures for the circuit breaker: rows the maintenance
    pass had to Block because a recorded run on this install died. A
    'dispatch refused' line is an admission refusal - the run never
    launched - and a row that self-Blocked (a deliberate dependency
    stand-down) never reaches maint at all, so neither may feed the fail
    streak. Counting refusal lines re-armed the 3-strike breaker every
    pass while nothing had actually died; a dead run that delivered work
    lands in maint["surfaced"] instead and correctly counts as nothing."""
    return len(maint.get("blocked") or [])


def _lane_order(found: list, focus: set[str]) -> list:
    """Priority lanes: (1) non-auto triggers, (2) focus-repo autos, (3) other
    autos. focus_order already sorts focus-first; the auto/non-auto split goes
    ahead of it, stable, so each lane keeps focus order inside."""
    found = focus_order(found, lambda t: t.get("repo"), focus)
    return [t for t in found if not _is_auto(t)] + [t for t in found if _is_auto(t)]


def wake_gate(settings, now: datetime, wake_usage=None) -> dict:
    """The tick's wake ceilings as one value: the count backstop, the
    self-calibrated wake-minute cap, the bucket's state and the day's measured
    minutes (None when the install measures no budget). Self-calibration: a
    real limit this week proved a smaller day than configured - the effective
    ceiling only ever tightens, and wake_pool selects which pools' observations
    apply."""
    limits = settings.limits
    minute_cap = limits.max_wake_minutes_per_day
    if minute_cap > 0:
        for pool in _wake_pools(limits):
            try:
                obs = spend.observed_capacity(settings, now.astimezone(), pool)
            except Exception:                            # noqa: BLE001
                obs = None
            if obs and obs.get("minutes") is not None:
                minute_cap = min(minute_cap, float(obs["minutes"]))
    # The smart wake limit: the count stays the pathological-loop backstop while
    # the budget reader's minutes_today caps the real resource. minutes None
    # (no [budget], or the reader failed) means count-only gating.
    try:
        usage = (wake_usage or _wake_usage)(settings, now.astimezone())
    except Exception as exc:
        _log(settings, f"wake minutes unreadable, not gating: {exc}")
        usage = None
    minutes = None if usage is None else float(usage.get("minutes_today") or 0.0)
    return {"cap": limits.max_wakes_per_day, "minute_cap": minute_cap,
            "reserve": limits.wake_reserve_minutes, "cost": limits.wake_cost_minutes,
            "bucket_on": _wake_burst(limits) > 0, "minutes": minutes}


def admit_wakes(settings, state, found: list, gate: dict, now: datetime,
                notify_fn) -> int:
    """Write the surviving triggers to the inbox inside the day's caps and the
    token bucket: count/minutes caps announce once then stop the lane, the
    circuit breaker waits out cooldown, an empty bucket paces rather than
    stops, and autos yield to non-auto wakes inside the reserve."""
    limits = settings.limits
    cap, minute_cap = gate["cap"], gate["minute_cap"]
    reserve, cost = gate["reserve"], gate["cost"]
    bucket_on, minutes = gate["bucket_on"], gate["minutes"]
    cooling = _cooling_down(state, now)
    if cooling and found:
        _log(settings, f"pacing: circuit breaker open until {state.cooldown_until}; "
                       f"{len(found)} trigger(s) wait")
    written = 0
    for trig in found:
        count_hit = state.wakes >= cap
        minutes_hit = minutes is not None and minute_cap > 0 and minutes >= minute_cap
        if count_hit or minutes_hit:
            if not state.cap_notified:
                messages.deliver(notify_fn, Message(
                    sender=messages.sender_of(settings), category="fyi",
                    what="today's wake cap is reached",
                    affects=_cap_message(limits, state.wakes, minutes,
                                         minutes_hit, minute_cap)))
                state.cap_notified = True
            break
        if cooling:
            break           # circuit breaker: no new wakes until cooldown_until
        if bucket_on and state.wake_bucket < cost:
            # Pacing, not a day-stop: the bucket refills through the day.
            if not state.pace_notified:
                messages.deliver(notify_fn, Message(
                    sender=messages.sender_of(settings), category="fyi",
                    what="wakes are being paced",
                    affects=_pacing_message(limits, state)))
                state.pace_notified = True
            break
        auto = _is_auto(trig)
        # Inside the reserve - of the daily pool OR of the bucket - the
        # self-generated tail yields to non-auto wakes.
        if auto and ((minutes is not None and minute_cap > 0
                      and minute_cap - minutes < reserve)
                     or (bucket_on and state.wake_bucket < reserve)):
            continue
        trig["auto"] = auto     # marked at write time; Auto_* is the honest signal
        inbox.write(trig, settings.inbox)
        state.handled.add(trig["key"])
        state.wakes += 1
        if bucket_on:
            state.wake_bucket = max(0.0, state.wake_bucket - cost)
        written += 1
    return written


def dispatch_feedback(state, maint: dict, now: datetime, settings) -> bool:
    """Dispatch-level AIMD signals from one queue_maintenance pass: a launched
    run the pass had to Block (a dead pid, silent logs, no merge evidence)
    is a run failure; a launched one breaks the streak. A refused dispatch
    counts as nothing - the run never launched on this install. (Run deaths
    feed in via the headless outcomes and the budget Limit signals too.)
    Returns False when this tick is no longer clean."""
    clean = True
    for _ in range(_blocked_run_failures(maint)):
        _run_outcome(state, None, now, settings)
        clean = False
    if maint["dispatched"]:
        state.fail_streak = 0
    return clean


def dispatch_lane(settings, deps, state, now: datetime, *, devin_ok: bool,
                  claude_ok: bool, notify_fn, wake_usage=None) -> dict:
    """The tick's work lane once `deps` is up. Harness-critical launches lead:
    the detached verify lane/roadblock/failover sweep runs before bulk row
    maintenance, and the row ring itself is bounded to TICK_QUEUE_BUDGET_S with
    the persistent cursor + live per-row budgets from flow_slices. The backlog
    pass, trigger scan, wake gate and admission follow in the order run() has
    always used. `running` comes back so later passes see the same slot count."""
    from agentflow_loop.pulse_steps import backlog as backlog_steps
    from agentflow_loop.pulse_steps import queue as queue_steps

    tick_watchdog.note_step("lane sweeps")
    queue_steps.lane_sweeps(settings, deps, now)
    running, focus = queue_steps.dispatch_context(settings, deps)
    tick_watchdog.note_step("queue maintenance")
    maint = queue_steps.queue_maintenance(settings, deps, now, running, focus,
                                          dispatch_ok=devin_ok, notify_fn=notify_fn,
                                          budget_s=_tick_queue_budget(settings),
                                          slices=_queue_slices(settings, state),
                                          dispatch_first=True)
    tick_watchdog.note_step("queue report")
    queue_steps.report_maintenance(settings, maint)
    running += len(maint["dispatched"])
    clean = dispatch_feedback(state, maint, now, settings)
    error = None

    if devin_ok and running < hardware_alerts.agent_cap(settings, now):
        tick_watchdog.note_step("backlog pass")
        try:
            backlog_steps.backlog_pass(settings, deps, now, maint, focus)
        except Exception as exc:
            _log(settings, f"backlog pass failed: {exc}")

    ok = st.notify_ok(now)
    tick_watchdog.note_step("trigger scan")
    try:
        found = queue_steps.detect_triggers(settings, deps, state, now, ok)
    except Exception as exc:
        _log(settings, f"queue unavailable: {exc}")
        error = str(exc)
        found = []
    tick_watchdog.note_step("wake gate")
    gate = wake_gate(settings, now, wake_usage)
    # Priority lanes: sanctioned (non-auto) work first, then focus-repo
    # autos, then other autos - inside each lane focus leads.
    found = _lane_order(found, focus)
    if not claude_ok:
        found = []          # paused for budget: the triggers are found again after the reset
    if (getattr(settings, "review", None) or {}).get("enabled"):
        tick_watchdog.note_step("review precheck")
        found = queue_steps._precheck_reviews(settings, deps, found, state)
    tick_watchdog.note_step("admit wakes")
    written = admit_wakes(settings, state, found, gate, now, notify_fn)
    return {"written": written, "running": running, "error": error,
            "clean": clean}


def _headless_disk_hold(settings) -> str | None:
    """The 30 GB state-drive floor for a headless run
    (AgentFlow_Devin_Store_Janitor_Directive item 4): the reason string when
    free space is under it, else None. An unreadable probe fails open like
    every other gate here."""
    try:
        from agentflow_loop import disk_pressure as dp
        free = dp.state_free_gb(settings)
        return dp.floor_hold(free, dp.HEADLESS_MIN_FREE_GB, "headless run")
    except Exception:                                                    # noqa: BLE001
        return None


def drain_inbox(settings, deps, state, now: datetime, notify_fn, claude_ok: bool,
                resident_up: bool, clean_tick: bool, *,
                budget_s: float = FALLBACK_BUDGET_S) -> tuple[int, int, bool]:
    """Run the pending inbox triggers headless - the resident's fallback lane,
    time-boxed by FALLBACK_BUDGET_S (or `budget_s` for a caller with less room,
    e.g. the flow level's bounded intake pass) - and feed each outcome back
    into AIMD. Returns (headless, clean_runs, clean_tick)."""
    started = time.monotonic()
    headless = clean_runs = 0
    for path in (inbox.pending(settings.inbox) if claude_ok else []):
        if time.monotonic() - started > budget_s:
            break
        disk_hold = _headless_disk_hold(settings)
        if disk_hold is not None:
            _log(settings, f"{disk_hold}; headless {path.stem} not started")
            break
        if not resident_up or inbox.older_than(path, now, FALLBACK_AFTER_MIN):
            try:
                tick_watchdog.note_step(f"headless {path.stem}")
                outcome = _run_headless(settings, path, now, deps, notify_fn)
                headless += 1
            except Exception as exc:
                _log(settings, f"headless {path.stem} failed: {exc}")
                outcome = None
            # AIMD feedback: a dead run slows the refill (and can open the
            # breaker); an ok one resets the streak toward a clean tick.
            _run_outcome(state, outcome, now, settings)
            if outcome == "ok":
                clean_runs += 1
            else:
                clean_tick = False
            st.save(state, settings.state_file)
    return headless, clean_runs, clean_tick


def register_steps(registry) -> None:
    """Register the pacing cluster under the names run() has always used, plus
    the pipeline passes built from its inline logic. The wake admission and the
    inbox/dispatch path are tier 1: a tier-2 overrun must never starve them."""
    from agentflow_loop.pulse_steps import TIER_ESSENTIAL
    registry("_is_auto", _is_auto)
    registry("_wake_pools", _wake_pools)
    registry("_wake_usage", _wake_usage)
    registry("_cap_message", _cap_message)
    registry("_wake_burst", _wake_burst)
    registry("_refill_bucket", _refill_bucket)
    registry("_halve_rate", _halve_rate)
    registry("_limit_signals", _limit_signals)
    registry("_pacing_message", _pacing_message)
    registry("_cooling_down", _cooling_down)
    registry("_run_outcome", _run_outcome)
    registry("_blocked_run_failures", _blocked_run_failures)
    registry("_lane_order", _lane_order)
    registry("wake_gate", wake_gate, tier=TIER_ESSENTIAL)
    registry("admit_wakes", admit_wakes, tier=TIER_ESSENTIAL)
    registry("dispatch_feedback", dispatch_feedback)
    registry("dispatch_lane", dispatch_lane, tier=TIER_ESSENTIAL)
    registry("drain_inbox", drain_inbox, tier=TIER_ESSENTIAL)
