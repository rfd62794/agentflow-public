"""Dispatch admission: the capacity gate every launch passes.

The tick gates queue maintenance on ``limits.max_concurrent_agents``, the
RAM/CPU/battery floor (``resources.resources_ok``) and the budget pause
(``spend.verdict``) — but ``approve()`` and ``redispatch()`` used to reach
``_dispatch()`` directly and start a run no matter how loaded the install
already was. On 2026-09-23 eight delegated approvals launched eight devin
runs in ~2 minutes on an install configured for one concurrent agent.

The check lives at the same choke point the protected-repo, host-scope and
dependency gates already use — ``_dispatch()`` — so approve, redispatch,
``dispatch_directive`` and the tick all honour it. A hold is not a failure:
the directive keeps its Approved status and the next tick dispatches it when
a slot frees — same posture as ``gates.unmet``.

``max_concurrent_agents`` is the hard ceiling, not the slot count:
``effective_limit`` asks how many agents the measured headroom (free RAM,
sustained CPU, ``solo_hours``, the budget reserve) actually supports under
it — the ceiling is policy, the slots are a measurement.
"""

from __future__ import annotations

from datetime import datetime, time
from types import SimpleNamespace
from typing import Any

from directive_queue_mcp import config, lane_gate, runner, scan_memo
from directive_queue_mcp.focus_gate import _focus_hold, _followed_focus, _peer_docs  # noqa: F401
from directive_queue_mcp.scanner import queue_name


def _load_settings() -> Any | None:
    """The install's settings via agentflow_loop, or None when this queue is
    running without an AgentFlow install (standalone use) — no install context
    means nothing to gate on, matching the budget gate's fail-open posture for
    unreadable sources."""
    try:
        from agentflow_loop import config as loop_config
        return loop_config.load()
    except Exception:
        return None


def _resources_ok(settings) -> tuple[bool, str]:
    try:
        from agentflow_loop import resources
        return resources.resources_ok(settings, datetime.now())
    except Exception as exc:
        # An unreadable probe must never stop the loop (spec B5) — allow.
        return True, f"resource gate unreadable: {exc}"


def _budget_hold(agent: str, settings, model: str = "") -> str | None:
    """None when the install measures no budget, the agent has no budget lane,
    or the lane is open; the refusal reason when the lane is paused.

    A devin dispatch whose resolved ``model`` is free ([budget]
    devin_free_models, default swe-2-*) reads the row's ``free_ok`` /
    ``free_reason`` - the paid-quota pause does not price free models.
    A paid or empty model (account default is paid), a claude agent, and a
    row with no ``free_ok`` all use ``ok`` / ``reason`` as before."""
    if not getattr(settings, "budget", None):
        return None
    lane = "devin" if agent in runner.DEVIN_AGENTS else \
           "claude" if agent in runner.CLAUDE_AGENTS else None
    if lane is None:
        return None
    try:
        from agentflow_loop import spend
        # latest() is the dispatch path's stale-ok read: bounded age, never a
        # refresh; None (no measurement) is "allowed", the fail-open posture.
        picture = spend.latest(settings, datetime.now().astimezone())
        if picture is None:
            return None
        verdict = spend.verdict(picture, lane)
        if lane == "devin" and model:
            try:
                from agentflow_loop import devin_meter
                free = devin_meter.is_free_model(settings, model)
            except Exception:
                free = False            # an unreadable set treats the launch as paid
            if free and "free_ok" in verdict:
                if verdict.get("free_ok"):
                    return None
                return (f"{lane} budget paused: "
                        f"{verdict.get('free_reason') or 'limit reached'}")
        if verdict.get("ok", True):
            return None
        return f"{lane} budget paused: {verdict.get('reason') or 'limit reached'}"
    except Exception:
        return None  # unreadable source never stops the loop


def _self_work_hold(agent: str, settings, seams, policy: str | None) -> str | None:
    """None unless this dispatch is itself self-work (a non-null Policy row) AND the
    harness-wide self-work share is over [harness].self_work_share_max. Human- and
    order-authored dispatches (no Policy row) are never held here."""
    if not policy:
        return None
    cfg = getattr(settings, "harness", None) or {}
    try:
        # No `or 0.2` here: 0 is a real setting (cap <= 0 turns the gate off) -
        # only an absent or malformed key falls back to the 20% default.
        cap = float(cfg.get("self_work_share_max", 0.2))
    except (TypeError, ValueError):
        cap = 0.2
    if cap <= 0:
        return None
    try:
        from agentflow_loop import self_work
        clock = getattr(seams, "now", None) or datetime.now
        # self_work.current() is the same tick-scoped cache idiom the budget
        # picture reads use: a burst of dispatch attempts never rescans.
        picture = self_work.current(settings, clock())
        share = picture.share
    except Exception:
        return None                        # unreadable source never stops the loop
    if share is None or share <= cap:
        return None
    return f"self-work cap: {share:.0%} of harness dispatch time > {cap:.0%}"


def _free_ram() -> float:
    from agentflow_loop import resources
    return resources.free_ram_gb()


def _cpu_pct() -> float:
    from agentflow_loop import resources
    return resources.cpu_load_pct()


def _budget_minutes_left(agent: str, settings) -> tuple[str | None, float | None]:
    """(lane, minutes left) under the lane's tightest configured minute
    ceiling. (None, None) when the install measures no budget, the agent has
    no lane, or the picture is unreadable; (lane, None) when the row carries
    no minute ceilings (claude's lane is measured in units, not minutes).
    The reserve only closes on a measured gap - an unreadable budget source
    never stops the loop, same posture as _budget_hold."""
    if not getattr(settings, "budget", None):
        return None, None
    lane = "devin" if agent in runner.DEVIN_AGENTS else \
           "claude" if agent in runner.CLAUDE_AGENTS else None
    if lane is None:
        return None, None
    try:
        from agentflow_loop import spend
        # latest() like _budget_hold: bounded age, never a refresh; None reads
        # as the (None, None) unreadable-source answer.
        picture = spend.latest(settings, datetime.now().astimezone())
        if picture is None:
            return None, None
        row = spend.verdict(picture, lane)
        ceilings = row.get("ceilings") or {}
        left = []
        for cap_key, used_key in (("max_minutes_per_day", "minutes_today"),
                                  ("max_minutes_per_week", "minutes_week")):
            cap = ceilings.get(cap_key)
            if cap is not None:
                left.append(float(cap) - float(row.get(used_key) or 0.0))
        return lane, min(left) if left else None
    except Exception:
        return None, None


def _running(seams) -> int | None:
    """Live agent count on THIS machine, mirroring tick.running_count: an
    In-progress directive counts only when the run record's pid is alive —
    the sibling install's runs share the queue files, not this CPU. None
    when the count cannot be verified (fail closed, like the tick's
    "unknown: start nothing new")."""
    try:
        last_runs = seams.last_runs()
        count = 0
        for d in seams.directives():
            if getattr(d, "status", None) != "In progress":
                continue
            path = getattr(d, "path", None)
            if path is None:
                continue
            run = last_runs.get((str(getattr(d, "repo", "")).lower(),
                                 queue_name(path).lower()))
            try:
                count += bool(run) and seams.pid_alive(int(run.get("pid", 0)), run.get("proc_started"))
            except (TypeError, ValueError):
                pass
        return count
    except Exception:
        return None


def _solo_window(value) -> tuple[time, time] | None:
    """Parse "HH:MM-HH:MM" into (start, end); None when unset or malformed.
    config.load already validates the format, so a bad value reaching the gate
    is treated as no window rather than a silent pin."""
    try:
        start_s, end_s = str(value).strip().split("-", 1)
        return (datetime.strptime(start_s.strip(), "%H:%M").time(),
                datetime.strptime(end_s.strip(), "%H:%M").time())
    except (ValueError, AttributeError):
        return None


def _in_solo(window: tuple[time, time], now: datetime) -> bool:
    """True inside the window; an end at or before the start wraps midnight,
    like schedule.quiet_hours "22:00-07:00"."""
    start, end = window
    t = now.time()
    if start <= end:
        return start <= t < end
    return t >= start or t < end


def _typical_cost(settings, limits, agent: str) -> dict | None:
    """The resource ledger's measured price for this agent's kind
    (Agent_Resource_Tracking item 3): resource_sampler.priced's clamped p90s,
    or None - a ledger that cannot be read prices at the flat guesses, the
    fail-open posture every gate here takes toward an unreadable source."""
    try:
        from agentflow_loop import resource_sampler
        cost = resource_sampler.priced(
            limits, getattr(settings, "state_dir", None),
            resource_sampler.agent_kind(agent))
    except Exception:                                                    # noqa: BLE001
        return None
    try:
        from agentflow_loop import task_cost_calibration
        cost = task_cost_calibration.apply(settings, limits, agent, cost)
    except Exception:                                                    # noqa: BLE001
        pass                                   # a failed calibration keeps priced()'s figure
    return cost


def _shared_pid_note(settings) -> str:
    """The RAM hold's shared-pid suffix ("" on any failure, same fail-open
    posture as _typical_cost)."""
    try:
        from agentflow_loop import resource_shared_pid
        return resource_shared_pid.note(getattr(settings, "state_dir", None))
    except Exception:                                                    # noqa: BLE001
        return ""


def _ram_slots(limits, seams, cost: dict | None = None) -> tuple[int, str] | None:
    """Slots the measured free RAM carries at limits.agent_ram_gb each; None
    when the key is <= 0 (check off). An install that cannot measure RAM fails
    closed to 1 slot - the same posture as the unverifiable running count.

    `cost` is _typical_cost's record: once its kind has enough samples the
    measured p90 (already clamped to [flat x 0.5, flat x 4]) prices the slot
    and the reason says so; anything else is the flat guess, byte-for-byte."""
    per = getattr(limits, "agent_ram_gb", None)
    per = 3.0 if per is None else float(per)
    if per <= 0:
        return None
    probe = getattr(seams, "free_ram", None)
    if probe is None:
        return 1, "free RAM unmeasurable; failing closed to 1 slot"
    try:
        free = round(float(probe()), 1)
    except Exception as exc:
        return 1, f"free RAM unmeasurable ({exc}); failing closed to 1 slot"
    source = ""
    if cost and cost.get("measured") and float(cost.get("ram_gb") or 0) > 0:
        per = float(cost["ram_gb"])
        source = f" (measured p90 of {cost['n']} runs)"
    slots = int(free // per)
    return slots, (f"RAM headroom {slots} slot(s): {free} GB free // {per:g} "
                   f"GB/agent{source}")


def _cpu_slots(limits, seams, cost: dict | None = None) -> tuple[int, str] | None:
    """Slots that still leave limits.agent_cpu_pct of headroom under
    max_cpu_pct each - one more agent must leave the box under the ceiling,
    not land on it. None when the CPU gate is off (max_cpu_pct unset). An
    unmeasurable probe fails closed to 1 slot. `cost` is _ram_slots'."""
    ceiling = float(getattr(limits, "max_cpu_pct", 0) or 0)
    if ceiling <= 0:
        return None
    per = float(getattr(limits, "agent_cpu_pct", 0) or 25)
    probe = getattr(seams, "cpu_pct", None)
    if probe is None:
        return 1, "CPU load unmeasurable; failing closed to 1 slot"
    try:
        pct = round(float(probe()), 1)
    except Exception as exc:
        return 1, f"CPU load unmeasurable ({exc}); failing closed to 1 slot"
    source = ""
    if cost and cost.get("measured") and float(cost.get("cpu_pct") or 0) > 0:
        per = float(cost["cpu_pct"])
        source = f" (measured p90 of {cost['n']} runs)"
    slots = int((ceiling - pct) // per)
    if slots > 0 and pct + slots * per >= ceiling:
        slots -= 1                        # landing exactly on the ceiling is not under it
    return max(0, slots), (f"CPU headroom {max(0, slots)} slot(s): sustained {pct:g}% "
                           f"+ {per:g}%/agent must stay under {ceiling:g}%{source}")


def _heavy_hold(agent: str, settings, seams) -> str | None:
    """One heavy start at a time: a devin launch admits only with
    [harness] heavy_min_free_ram_gb (default 4.0) free and the heavy-lease
    open. Late import wrapped like _load_settings: a standalone queue gates on
    nothing, and a gate that raises never stops the loop. Admitting takes the
    lease for `heavy_settle_s`; a launch a later gate holds still lets the
    lease expire on its own settle window."""
    if agent not in runner.DEVIN_AGENTS:
        return None
    try:
        from agentflow_loop import heavy_gate
        dec = heavy_gate.admit(
            settings, kind="devin",
            holder=str(getattr(settings, "name", "") or "devin"),
            log=lambda line: None,
            free_ram=getattr(seams, "free_ram", None),
            pid_alive=getattr(seams, "pid_alive", None))
    except Exception:                                                    # noqa: BLE001
        return None                     # a standalone queue gates on nothing
    return None if dec.ok else dec.reason


def _state_volumes(_volume):
    """The `disk_free_gb` seam's real form: hardware_health_io's volume
    table, which disk_pressure.free_gb mines for the state drive. Lazy like
    every agentflow_loop read in this module; a standalone queue or a failed
    probe reads as no rows -> free_gb None -> the hold fails open."""
    try:
        from agentflow_loop import hardware_health_io
        return hardware_health_io.read_volumes()
    except Exception:
        return None


def _disk_hold(agent: str, settings, seams) -> str | None:
    """The state-drive free-space floor for a NEW dispatch
    (AgentFlow_Devin_Store_Janitor_Directive item 4): under 60 GB the row
    stays Approved for the next tick - a hold, not a failure. An absent
    seam or an unreadable probe never holds, the same fail-open posture the
    rest of this gate takes toward an unmeasurable source."""
    probe = getattr(seams, "disk_free_gb", None)
    if probe is None:
        return None
    try:
        from agentflow_loop import disk_pressure as dp
        volume = dp.volume_for(getattr(settings, "state_dir", "") or "") \
            or dp.config(settings)["volume"]
        free = dp.free_gb(volume, probe)
    except Exception as exc:            # noqa: BLE001
        # an unreadable source never stops the loop, but it is logged once per call
        import logging
        logging.getLogger(__name__).warning(
            "disk-hold: free space unreadable (%s); dispatch not held", exc)
        return None
    return dp.floor_hold(free, dp.dispatch_floor_gb(settings), "dispatch")


def _claude_allowance_hold(agent: str, claude_lane: str | None, settings, seams
                           ) -> str | None:
    """The sonnet/haiku allowance applied to a queue dispatch, or None.

    Queue-dispatched claude runs share the in-session gate's allowance: live
    leases PLUS live dispatched runs (runner.claude_lane_counts) feed
    allowance.compute identically on both sides (Claude_Model_Lanes §3.3).
    opus/fable are explicit-only lanes, ungated; no measurement is None —
    the budget/resource gates' fail-open posture."""
    if agent not in runner.CLAUDE_AGENTS or claude_lane not in ("sonnet", "haiku"):
        return None
    try:
        from agentflow_budget import allowance as allowance_mod, leases as leases_mod
        from agentflow_loop import spend
        now = seams.now()
        now = now.astimezone() if getattr(now, "tzinfo", None) is None else now
        running: dict[str, int] = {}
        leases_file = getattr(settings, "agent_leases_file", None)
        if leases_file:
            running = dict(leases_mod.counts(leases_mod.read(leases_file, now)["leases"]))
        counts_fn = getattr(seams, "claude_lane_counts", None)
        for name, n in (counts_fn() if counts_fn else {}).items():
            running[name] = running.get(name, 0) + n
        picture = spend.latest(settings, now)
        if picture is None:
            return None                 # no measurement -> allowed (fail-open)
        a = allowance_mod.compute(picture, running, seams.free_ram(), settings)
        left = a.sonnet if claude_lane == "sonnet" else a.haiku
        if left <= 0:
            return f"{claude_lane} full ({a.reason})"
        return None
    except Exception:
        return None                     # an unreadable source never stops the loop


def _budget_reserve(agent: str, settings, seams) -> str | None:
    """The refusal reason when the agent's budget lane reports fewer minutes
    left than limits.budget_reserve_minutes; None when the reserve is off, the
    lane is unmeasured, or the gap is not binding. A hit means no NEW
    admissions - a running agent is never killed by this gate."""
    reserve = getattr(getattr(settings, "limits", None), "budget_reserve_minutes", None)
    reserve = 60.0 if reserve is None else float(reserve)
    if reserve <= 0:
        return None
    probe = getattr(seams, "budget_minutes_left", None)
    if probe is None:
        return None
    try:
        lane, left = probe(agent, settings)
    except Exception:
        return None                     # an unreadable budget source never stops the loop
    if lane is None or left is None or left >= reserve:
        return None
    return f"{lane} budget reserve: {left:g} min left < {reserve:g} min reserve"


def effective_limit(settings, now, seams, running: int = 0,
                    agent: str = "") -> tuple[int, str]:
    """How many agents may run right now, in total. min(hard ceiling, what the
    measured headroom supports), pinned to 1 inside solo_hours. The RAM and CPU
    probes count ADDITIONAL agents on top of `running` (the measured load
    already includes the running ones); the ceiling is a total. `running`
    defaults to 0, which keeps every caller that omits it unchanged; `agent`
    (the queue agent being admitted) selects the measured per-kind cost, and
    defaults to none - the flat guesses, exactly as before."""
    limits = getattr(settings, "limits", None)
    try:
        from agentflow_loop import power as loop_power
        limits = loop_power.mode_limits(settings, now)
    except Exception:
        pass                                        # unreadable/unimportable: fall back unchanged
    ceiling = int(getattr(limits, "max_concurrent_agents", 0) or 0)
    if ceiling <= 0:
        return 0, "max_concurrent_agents unset; no concurrency gate"
    window = _solo_window(getattr(limits, "solo_hours", "") or "")
    if window is not None and _in_solo(window, now):
        return 1, (f"solo_hours {window[0]:%H:%M}-{window[1]:%H:%M}: "
                   "at most 1 agent inside the window")
    cost = None
    if agent:
        try:
            cost = (getattr(seams, "typical_cost", None) or _typical_cost)(
                settings, limits, agent)
        except Exception:                                                # noqa: BLE001
            cost = None                 # an unreadable ledger prices at the flat guesses
    limit, why = ceiling, f"max_concurrent_agents={ceiling}"
    for probe in (_ram_slots, _cpu_slots):
        slots = probe(limits, seams, cost)
        if slots is not None and running + slots[0] < limit:
            limit, why = running + slots[0], slots[1]
    if why.startswith("RAM headroom"):
        why += (getattr(seams, "shared_pid_note", None)
                or _shared_pid_note)(settings)
    return limit, why


def default_seams() -> SimpleNamespace:
    return SimpleNamespace(
        settings=_load_settings,
        directives=lambda: scan_memo.scan_workspace(config.WORKSPACE_ROOT),
        last_runs=runner.last_runs,
        pid_alive=runner.pid_alive,
        resources_ok=_resources_ok,
        budget_hold=_budget_hold,
        now=datetime.now,
        peer_docs=_peer_docs,
        free_ram=_free_ram,
        cpu_pct=_cpu_pct,
        budget_minutes_left=_budget_minutes_left,
        claude_lane_counts=runner.claude_lane_counts,
        typical_cost=_typical_cost,
        disk_free_gb=_state_volumes,
    )


def hold(agent: str, seams=None, repo: str | None = None, *,
         claude_lane: str | None = None, policy: str | None = None,
         model: str = "", lane_force: str | None = None) -> str | None:
    """None = the launch may proceed; a reason string = hold the dispatch.

    Evaluated inside _dispatch, right before the remote claim — cheap local
    probes first: the focus gate (a hard/hyper focus holds any dispatch whose
    repo is outside the family — the *which* gate, before any probe spends
    effort on a directive that is going to be held anyway), then the count,
    RAM and CPU slots, then the budget read (the *how many* gate), then the
    harness self-work cap (`policy` is the dispatching directive's own Policy
    queue row — the cap only ever gates machine-authored work), then the
    claude per-lane allowance (claude_lane is the dispatch's resolved lane
    name). A settings-less install (no agentflow_loop) gates on nothing; an
    unverifiable running count holds, because dispatching blind is how the
    8-run pile-up happened.

    Side effect: for a devin agent that reaches the heavy gate, hold() takes
    a real `heavy_settle_s` lease (each devin probe is not read-only).
    """
    seams = seams or default_seams()
    settings = seams.settings()
    if settings is None:
        return None
    if repo:
        clock = getattr(seams, "now", None) or datetime.now
        focused = _focus_hold(str(repo), settings, clock(), seams)
        if focused is not None:
            return focused
    ceiling = int(getattr(getattr(settings, "limits", None), "max_concurrent_agents", 0) or 0)
    if ceiling > 0:
        running = _running(seams)
        if running is None:
            return "cannot verify how many agents are running"
        clock = getattr(seams, "now", None) or datetime.now
        limit, why = effective_limit(settings, clock(), seams, running=running,
                                     agent=agent)
        if running < limit:
            # A slot is open; the budget reserve can still close it by pinning
            # the effective limit to the running count.
            reserve = _budget_reserve(agent, settings, seams)
            if reserve is not None:
                limit, why = running, reserve
        if running >= limit:
            if running:
                return f"{running} agent(s) already running ({why})"
            return f"no free slots ({why})"
    ok, why = seams.resources_ok(settings)
    if not ok:
        return why or "resource floor not met"
    disk = _disk_hold(agent, settings, seams)
    if disk:
        return disk
    # The model only reaches the budget seam when it is known (a devin
    # dispatch's resolved launch model) - a no-model call keeps the
    # two-argument shape the existing test seams use.
    budget = seams.budget_hold(agent, settings, model=model) if model \
        else seams.budget_hold(agent, settings)
    if budget:
        return budget
    limited = lane_gate.hold(agent, settings, model, force=lane_force)  # lane_force: this gate only
    if limited:
        return limited
    self_work = _self_work_hold(agent, settings, seams, policy)
    if self_work:
        return self_work
    heavy = _heavy_hold(agent, settings, seams)
    if heavy:
        return heavy
    return _claude_allowance_hold(agent, claude_lane, settings, seams)
