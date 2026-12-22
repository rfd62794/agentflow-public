"""What each lane runs on the lane host (core_lane): the janitor lane and the
verify lane, built from the seams that already exist - nothing here decides
anything a janitor kind or the verify lane did not already decide.

- janitor lane: one step, the same `janitor.janitor_pass(settings, now,
  dry_run=None)` the tick called, under its own [janitor] budgets and cursors.
- verify lane: a quick `requests` step that measures the oldest open verify
  request, then one `verify` pass (`verify_lane.run_one`, the entry the tick's
  detached worker calls: same ordering, admission, heavy-start gate and
  governor), then the `review` step when [verify_lane] review is on.

The verify heartbeat publishes `oldest_request_age_s` - computed from the oldest
open request's own origin time, so no tick, slow or not, can reset it; `agentflow
doctor` flags it over [core] verify_request_max_age_s (Core_Lane_Split WP4).
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from agentflow_loop import core_lane

JANITOR_INTERVAL_S = 120.0
VERIFY_INTERVAL_S = 30.0
#: Deadline when [janitor] pass_budget_s is 0 (no cap): the pass is bounded by
#: its rows, so this only stops a truly hung one.
JANITOR_NO_BUDGET_DEADLINE_S = 900.0
#: Suites run up to 5400 s (verify_lane), plus the lane's own bookkeeping.
VERIFY_DEADLINE_S = 6300.0
REVIEW_DEADLINE_S = 1800.0
REQUESTS_DEADLINE_S = 120.0
#: [core] verify_request_max_age_s default: past this the doctor names it.
DEFAULT_REQUEST_MAX_AGE_S = 1800


@dataclass
class Plan:
    steps: list
    interval_s: float
    extra: object = None            # heartbeat hook: extra(now_epoch) -> dict


# --- janitor ------------------------------------------------------------------


def janitor_plan(settings, *, janitor_pass=None) -> Plan:
    from agentflow_loop import janitor
    budget = janitor._cfg(settings)["pass_budget_s"]
    deadline = budget * 2 if budget else JANITOR_NO_BUDGET_DEADLINE_S
    from agentflow_loop import janitor_pace
    if janitor_pace.enabled(settings):      # a full paced pass may run up to ceiling_s
        pace_cfg = janitor_pace.config_for(settings, janitor._cfg(settings))
        deadline = max(deadline, pace_cfg["ceiling_s"] + 60)

    def run():
        from agentflow_loop.pulse_steps import janitor_step
        ran, out = janitor_step.guarded(settings, lambda: (
            janitor_pass or janitor.janitor_pass)(settings, datetime.now(), dry_run=None))
        if not ran:                         # a tick pass holds the janitor lock
            return {"busy": 1}
        out = out if isinstance(out, dict) else {}
        return {key: len(out.get(key) or ()) for key in ("reaped", "errors", "deferred")}

    return Plan([core_lane.Step("janitor", run, deadline)], JANITOR_INTERVAL_S)


# --- verify -------------------------------------------------------------------


def _epoch(text) -> float | None:
    try:
        when = datetime.fromisoformat(str(text))
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.timestamp()


def oldest_open_request(ledger) -> dict:
    """{"at", "id", "open"}: the oldest still-open request by the time it first
    entered the ledger (origin_at, which a requeue never resets)."""
    from agentflow_loop import verify_ledger
    best = None
    opened = verify_ledger.open_requests(ledger.read())
    for req in opened:
        at = _epoch(req.get("origin_at") or req.get("requested_at"))
        if at is not None and (best is None or at < best[0]):
            best = (at, req.get("id"))
    return {"at": best[0] if best else None, "id": best[1] if best else None,
            "open": len(opened)}


def _opted_in(settings) -> bool:
    return bool((getattr(settings, "verify_lane", None) or {}).get("enabled")
                or (getattr(settings, "verify", None) or {}).get("accept_requests"))


def verify_plan(settings, *, ledger=None) -> Plan:
    from agentflow_loop import verify_lane
    box: dict = {}

    def requests():
        if not (getattr(settings, "verify", None) or {}).get("accept_requests"):
            return {"idle": "no request ledger"}
        try:
            led = ledger or verify_lane.default_ledger(settings)
            if led is None:
                box.clear()
                return {"ledger": "none"}
            box.update(oldest_open_request(led))
        except Exception:                                               # noqa: BLE001
            box.clear()
            return {"ledger": "unreadable"}
        return {"open": box["open"]}

    def verify():
        if not _opted_in(settings):
            return {"idle": "no verify opt-in"}
        holder = getattr(settings, "name", "") or "verify-lane"
        got = verify_lane.run_one(Path(settings.workspace), settings.state_dir,
                                  holder, settings=settings)
        return {k: got.get(k) for k in ("repo", "branch", "outcome")} if got else {}

    def review():
        from agentflow_loop import levels, review_step
        review_step.run_one(settings, levels._deps(settings))

    def extra(now):
        at = box.get("at")
        return {"oldest_request_age_s": None if at is None else round(max(0.0, now - at)),
                "oldest_request_id": box.get("id"), "open_requests": box.get("open", 0)}

    steps = [core_lane.Step("requests", requests, REQUESTS_DEADLINE_S),
             core_lane.Step("verify", verify, VERIFY_DEADLINE_S)]
    lane_cfg = getattr(settings, "verify_lane", None) or {}
    if lane_cfg.get("enabled") and lane_cfg.get("review"):
        steps.append(core_lane.Step("review", review, REVIEW_DEADLINE_S))
    return Plan(steps, VERIFY_INTERVAL_S, extra)


# --- host, doctor ---------------------------------------------------------------


PLANS = {"janitor": janitor_plan, "verify": verify_plan}


def build_host(name: str, settings) -> core_lane.LaneHost:
    plan = PLANS[name](settings)

    def log(line):
        from agentflow_loop import tick
        tick._log(settings, f"lane {name}: {line}")

    return core_lane.LaneHost(settings.state_dir, name, plan.steps,
                              interval_s=plan.interval_s, extra=plan.extra, log=log)


def doctor_checks(settings, *, now: float | None = None, busy=None,
                  pid_alive=None) -> list[tuple[bool, str]]:
    """The starvation guard: one `core verify request age` row from a live verify
    lane heartbeat (nothing when there is no lane, it is hung - the watchdog row
    says so - or no request is open), plus the `heavy suites` row."""
    return _request_age_rows(settings, now) + heavy_suites_rows(
        settings, now=now, busy=busy, pid_alive=pid_alive)


def heavy_suites_rows(settings, *, now: float | None = None, busy=None,
                      pid_alive=None) -> list[tuple[bool, str]]:
    """`heavy suites: <holders>/<effective> (busy=<bool>)`: red when more live
    slot holders than the effective count have stood for longer than one verify
    interval (measured from the newest holder's start, the moment the count last
    grew), naming the holders. Reads the slot sidecar files only - no process
    scan, no kill. Nothing when the slot is disabled, there is no state_dir, or the box is idle
    (no live holder and not busy)."""
    from agentflow_loop import heavy_test_slot
    enabled, slots, _wait = heavy_test_slot.config_of(settings)
    sd = getattr(settings, "state_dir", None)
    if not enabled or not sd:
        return []
    try:
        is_busy = busy(settings, None) if callable(busy) else (
            bool(busy) if busy is not None else None)
        if is_busy is None:
            from agentflow_loop import headroom_admission
            is_busy = headroom_admission.busy(settings, None)
        effective = heavy_test_slot.effective_slots(settings, busy=is_busy)
        held = heavy_test_slot.live_holders(sd, slots, pid_alive)
    except Exception:                                                   # noqa: BLE001
        return []
    if not held and not is_busy:
        return []                       # idle box: nothing to say
    row = f"heavy suites: {len(held)}/{effective} (busy={is_busy})"
    now_ts = time.time() if now is None else float(now)
    newest = max((h["at"] for h in held), default=0.0)
    if len(held) > effective and now_ts - newest > VERIFY_INTERVAL_S:
        names = ", ".join(f"pid {h['pid']} ({h['verb']})" for h in held)
        return [(False, f"{row} - more suites running than the box admits: {names}")]
    return [(True, row)]


def _request_age_rows(settings, now) -> list[tuple[bool, str]]:
    rec, _age, stale = core_lane.read_heartbeat(settings.state_dir, "verify", now=now)
    age = (rec or {}).get("oldest_request_age_s")
    if rec is None or stale or not isinstance(age, (int, float)):
        return []
    core = getattr(settings, "core", None) or {}
    limit = core.get("verify_request_max_age_s")
    limit = (limit if isinstance(limit, (int, float))
             and not isinstance(limit, bool) and limit > 0
             else DEFAULT_REQUEST_MAX_AGE_S)
    who = rec.get("oldest_request_id") or "unknown"
    if age > limit:
        return [(False, f"core verify request age: oldest open request {who} has "
                        f"waited {int(age)}s (bound {int(limit)}s) - the verify lane "
                        "is not getting to it")]
    return [(True, f"core verify request age: oldest open request {int(age)}s "
                   f"(bound {int(limit)}s)")]
