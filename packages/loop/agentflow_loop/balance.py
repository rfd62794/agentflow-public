"""Capacity-aware dispatch: which install takes an unscoped directive.

Spec: docs/superpowers/specs/2026-09-23-capacity-sharing.md. Opt-in: an install
balances only with `[collective] balance = true` (default off). The dispatching
install reads each peer's published status.json through peers.cached - the same
fetch/cache the board and chat use - keeps the peers able to take the lane right
now, and picks the one with the most headroom, measured the same way this
install publishes its own.

Headroom = agents_max - agents_running; a tie breaks on free_ram_mb. The
dispatching install's own measurement joins the same comparison, so a peer wins
only strictly - a tie stays local, and no fresh peer status at all is a plain
local dispatch, exactly as before. A peer pick is returned to the dispatcher,
which writes the ordinary Approved -> Blocked "handoff:" record the receiving
install's takeover already picks up - no second claim path.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

from agentflow_loop import peers, spend

#: The unscoped lane every install takes unless [collective] accepts says
#: otherwise - today's implicit behaviour for `assigned_to: devin`.
DEFAULT_ACCEPTS = ("devin",)


# --- the machine-touching defaults; tests replace this whole namespace ---------


def _scan(workspace):
    from directive_queue_mcp import scan_memo
    return scan_memo.scan_workspace(workspace)


def _last_runs():
    from directive_queue_mcp import runner
    return runner.last_runs()


def _pid_alive(pid, proc_started=None):
    from directive_queue_mcp import runner
    return runner.pid_alive(pid, proc_started)


def _free_ram_gb():
    from agentflow_loop import resources
    return resources.free_ram_gb()


def _cpu_pct():
    from agentflow_loop import resources
    return resources.cpu_load_pct()


def _spend_current(settings):
    # Reached on the dispatch path via service._balance_context, so the stale-ok
    # read: latest() bounds the age and never refreshes; None (no measurement)
    # is shaped like the old unreadable-source answer - budget_headroom's
    # not-a-dict guard already returns {}.
    return spend.latest(settings)


def default_seams() -> SimpleNamespace:
    return SimpleNamespace(
        scan=_scan, last_runs=_last_runs, pid_alive=_pid_alive,
        free_ram=_free_ram_gb, cpu_pct=_cpu_pct, spend_current=_spend_current,
        peers_cached=lambda settings, now: peers.cached(settings, now))


def _all_seams(seams) -> SimpleNamespace:
    merged = dict(vars(default_seams()))
    if seams is not None:
        merged.update(vars(seams) if hasattr(seams, "__dict__") else seams)
    return SimpleNamespace(**merged)


def load_settings():
    """The install's settings; raises when there is no agentflow.toml - the
    caller treats that as 'no install configured, no balancing'."""
    from agentflow_loop import config
    return config.load()


def enabled(settings) -> bool:
    coll = getattr(settings, "collective", None)
    return bool(isinstance(coll, dict) and coll.get("balance"))


def _conf(settings) -> dict:
    coll = getattr(settings, "collective", None)
    return coll if isinstance(coll, dict) else {}


def _stale_minutes(settings) -> float:
    try:
        return float(_conf(settings).get("stale_minutes") or peers.DEFAULT_STALE_MINUTES)
    except (TypeError, ValueError):
        return peers.DEFAULT_STALE_MINUTES


def _parse_dt(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


# --- measurement (shared with collective.build's capacity block) ---------------


def _admission_seams(settings, seams) -> SimpleNamespace:
    """The namespace directive_queue_mcp.admission's helpers read."""
    return SimpleNamespace(
        settings=lambda: settings,
        directives=lambda: seams.scan(settings.workspace),
        last_runs=seams.last_runs, pid_alive=seams.pid_alive,
        free_ram=seams.free_ram, cpu_pct=seams.cpu_pct)


def local_capacity(settings, now: datetime, seams) -> dict:
    """This install's own measurements, exactly as the published capacity block
    reports them: live-pid count from admission._running, the effective slot
    count from admission.effective_limit (max_agents, solo_hours, RAM and CPU
    slots), free RAM in MB. A measurement that cannot be made comes back None -
    never a fabricated number."""
    from directive_queue_mcp import admission
    out = {"agents_running": None, "agents_max": None, "free_ram_mb": None}
    adm = _admission_seams(settings, seams)
    try:
        out["agents_running"] = admission._running(adm)
    except Exception:                                                    # noqa: BLE001
        pass
    try:
        out["agents_max"], _ = admission.effective_limit(settings, now, adm)
    except Exception:                                                    # noqa: BLE001
        pass
    try:
        out["free_ram_mb"] = int(round(float(seams.free_ram()) * 1024))
    except Exception:                                                    # noqa: BLE001
        pass
    return out


def headroom(capacity: dict) -> int | None:
    """agents_max - agents_running, the spec's one formula. None when either
    number is missing: an unmeasurable install claims no headroom."""
    if not isinstance(capacity, dict):
        return None
    try:
        return int(capacity["agents_max"]) - int(capacity["agents_running"])
    except (KeyError, TypeError, ValueError):
        return None


def budget_headroom(settings, seams) -> dict:
    """The summary values the spec publishes: devin minutes left under the
    lane's tightest minute ceiling, and claude's 7-day window as a fraction.
    Numbers and lane names only - no raw ledgers cross. Empty when the install
    measures no budget or the picture cannot be built."""
    if not getattr(settings, "budget", None):
        return {}
    try:
        picture = seams.spend_current(settings)
    except Exception:                                                    # noqa: BLE001
        return {}
    if not isinstance(picture, dict):
        return {}
    out = {}
    devin = next((r for r in picture.get("agents") or []
                  if isinstance(r, dict) and r.get("agent") == "devin"), None)
    if devin is not None:
        left = []
        for cap_key, used_key in (("max_minutes_per_day", "minutes_today"),
                                  ("max_minutes_per_week", "minutes_week")):
            cap = (devin.get("ceilings") or {}).get(cap_key)
            if cap is None:
                continue
            try:
                left.append(float(cap) - float(devin.get(used_key) or 0.0))
            except (TypeError, ValueError):
                pass
        if left:
            out["devin_minutes_left"] = int(round(min(left)))
    claude = next((r for r in picture.get("agents") or []
                   if isinstance(r, dict) and r.get("agent") == "claude"), None)
    if claude is not None:
        pct = ((claude.get("ledgers") or {}).get("seven_day") or {}).get("pct")
        if pct is not None:
            try:
                out["claude_window_pct"] = round(float(pct) / 100.0, 3)
            except (TypeError, ValueError):
                pass
    return out


def busy_until(settings, now: datetime, horizon: timedelta) -> datetime | None:
    """The end of the install's solo_hours window when it covers now or starts
    inside `horizon` (how long a peer may act on this status document). Peers
    need not know why the install is busy - only until when. None when no
    window applies."""
    from directive_queue_mcp import admission
    window = admission._solo_window(getattr(getattr(settings, "limits", None),
                                            "solo_hours", "") or "")
    if window is None:
        return None
    start_t, end_t = window
    day = timedelta(days=1)
    if admission._in_solo(window, now):
        end_dt = now.replace(hour=end_t.hour, minute=end_t.minute,
                             second=0, microsecond=0)
        return end_dt if end_dt > now else end_dt + day
    start_dt = now.replace(hour=start_t.hour, minute=start_t.minute,
                           second=0, microsecond=0)
    if start_dt <= now:
        start_dt += day
    if start_dt - now > horizon:
        return None
    end_dt = start_dt.replace(hour=end_t.hour, minute=end_t.minute)
    return end_dt if end_dt > start_dt else end_dt + day


# --- the pick ------------------------------------------------------------------


def peer_verdict(entry: dict, agent: str, now: datetime,
                 stale_minutes: float) -> dict:
    """One peer's eligibility for this lane right now, with the reason when not.

    A peer is a target only when its published capacity block says so: it
    accepts the lane, its pulse is fresh (inside stale_minutes), it has a free
    slot (agents_running < agents_max), free RAM above the floor it published,
    and no busy_until covering now. Anything unreadable or missing fails
    closed - a silent peer is never a target.
    """
    entry = entry if isinstance(entry, dict) else {}
    install = str(entry.get("install") or "?")
    doc = entry.get("doc")
    label = str(doc.get("label") or install) if isinstance(doc, dict) else install
    verdict = {"install": install, "label": label, "eligible": False,
               "reason": "", "headroom": None, "free_ram_mb": None}
    if not isinstance(doc, dict):
        verdict["reason"] = str(entry.get("error") or "no status document")
        return verdict
    age = peers._age_s(doc.get("updated_at"), now)
    if age is None:
        verdict["reason"] = "updated_at unreadable"
        return verdict
    if age > stale_minutes * 60:
        verdict["reason"] = (f"status {int(age // 60)} min old "
                             f"(stale at {stale_minutes:g})")
        return verdict
    cap = doc.get("capacity")
    if not isinstance(cap, dict):
        verdict["reason"] = "no capacity block"
        return verdict
    accepts = cap.get("accepts")
    if not isinstance(accepts, (list, tuple)) or agent not in accepts:
        verdict["reason"] = f"does not accept {agent!r}"
        return verdict
    room = headroom(cap)
    if room is None:
        verdict["reason"] = "no agents_running/agents_max"
        return verdict
    if room <= 0:
        verdict["reason"] = (f"full: {cap.get('agents_running')}/"
                             f"{cap.get('agents_max')} slots")
        return verdict
    free = cap.get("free_ram_mb")
    if free is None:
        verdict["reason"] = "no free_ram_mb reading"
        return verdict
    try:
        free = float(free)
    except (TypeError, ValueError):
        verdict["reason"] = "free_ram_mb unreadable"
        return verdict
    floor = cap.get("min_free_ram_mb")
    if floor is not None:
        try:
            below = free < float(floor)
        except (TypeError, ValueError):
            verdict["reason"] = "min_free_ram_mb unreadable"
            return verdict
        if below:
            verdict["reason"] = f"free RAM {free:g} MB below its {floor} MB floor"
            return verdict
    elif free <= 0:
        verdict["reason"] = "no free RAM"
        return verdict
    busy = _parse_dt(cap.get("busy_until"))
    if busy is not None:
        if busy.tzinfo is not None:
            busy = busy.astimezone().replace(tzinfo=None)
        naive_now = (now.astimezone().replace(tzinfo=None)
                     if now.tzinfo is not None else now)
        if busy > naive_now:
            verdict["reason"] = f"busy until {busy:%H:%M}"
            return verdict
    verdict.update(eligible=True, headroom=room, free_ram_mb=free)
    return verdict


def choose(settings, agent: str, now: datetime | None = None, seams=None) -> dict:
    """The balance decision for one dispatch.

    {"peer": verdict|None, "peers": [verdicts], "local": local_capacity}.
    `peer` is the winner only when it strictly beats this install on
    (headroom, free_ram_mb); None means dispatch locally - either self won or
    no peer was a candidate, the fail-closed default.
    """
    now = now or datetime.now()
    seams = _all_seams(seams)
    stale_minutes = _stale_minutes(settings)
    entries = seams.peers_cached(settings, now) or []
    verdicts = [peer_verdict(e, agent, now, stale_minutes) for e in entries]
    local = local_capacity(settings, now, seams)
    local_key = (headroom(local) or 0, local.get("free_ram_mb") or 0)
    best = max((v for v in verdicts if v["eligible"]),
               key=lambda v: (v["headroom"], v["free_ram_mb"]), default=None)
    peer = best if best is not None \
        and (best["headroom"], best["free_ram_mb"]) > local_key else None
    return {"peer": peer, "peers": verdicts, "local": local}
