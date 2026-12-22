"""Recycle a stale, idle mailbox hub - the liveness tick's second chance.

update.run restarts the "AgentFlow Mailbox" task only when its own fast-forward
pulled code. A merge done another way (by hand, a peer's push, a restart that
failed to confirm) leaves the hub serving old code - doctor's staleness row says
so every pass. This module does the same recycle from liveness: when
[mailbox] serve_bind says this install hosts a hub, /health's code_commit lags
the checkout's hub-code head (doctor's own row, same HUB_PATHS scope) and the
hub reports idle_s >= 60 - no authenticated request for a minute - the task is
stopped, started and the launch confirmed, once per disk commit so a wedged hub
is not bounced every tick.

Every external effect goes through the injected `seams` namespace (stop_task,
start_task, task_started, git, hub_health, notify) - the same shape update.run
uses, so tests pass fakes and nothing here can reach a real task by accident.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from directive_queue_mcp import mailbox_client

from agentflow_loop import (doctor, mail_beat, mailbox_http, mailbox_manager,
                            mailbox_relay, messages, update)
from agentflow_loop.config import REPO_ROOT
from agentflow_loop.messages import Message

TASK = "AgentFlow Mailbox"
QUIET_S = 60.0


def real_seams() -> SimpleNamespace:
    """The production wiring `install-task mailbox` uses; tests inject fakes."""
    from agentflow_loop import levels
    return SimpleNamespace(stop_task=update.stop_task, start_task=levels._start_task,
                           task_started=update.task_started)


def restart(task: str, seams, now: datetime) -> bool:
    """stop_task, then start_task plus the task_started confirmation update.run
    makes. True only when the launch is confirmed - a start that never showed
    means the hub may still serve the old code, which is a failure here."""
    return bool(seams.stop_task(task)) and update._confirmed_start(seams, task, now)


def is_idle(health: dict, now, quiet_s: float = QUIET_S) -> bool:
    """True when /health reports idle_s >= quiet_s. A payload without idle_s
    (an older hub) is NOT idle: never recycle a hub whose idleness is unseen."""
    try:
        return float(health.get("idle_s")) >= quiet_s
    except (TypeError, ValueError):
        return False


def _disk_head(seams) -> str:
    git = getattr(seams, "git", None) or doctor._git
    code, out = git(REPO_ROOT, "rev-parse", "HEAD")
    return out.splitlines()[0].strip() if code == 0 and out.splitlines() else ""


def _observe_and_request(block: dict, settings, state: dict, now, health: dict) -> dict:
    """The manager's verdict on the REAL persisted state, then recycle_request.
    OFF unless `[mailbox.manager] recycle = true`; any failure -> no request."""
    if (block.get("manager") or {}).get("recycle") is not True:
        return state.get("mailbox_manager") or {}
    try:
        relay = mailbox_relay.open_relay(block)
        view = mailbox_manager.collect_view(relay) if relay is not None else {}
        sd = getattr(settings, "state_dir", None)
        bridge = mail_beat._load_json(Path(sd) / mail_beat.HEALTH_FILE) if sd else {}
        r = mailbox_manager.retention_of(block)
        obs = mailbox_manager.observe(health, view, bridge, state, now, r)
        mailbox_manager.recycle_request(obs, state, now, r.cooldown_s)
    except Exception:                                                # noqa: BLE001
        pass                                         # fail closed: no request
    return state.get("mailbox_manager") or {}


def run(settings, state: dict, now: datetime, seams) -> dict:
    """One liveness pass: recycle this install's hub when it is stale AND idle
    AND this disk commit has not had its one attempt. A manager wedge request
    still needs an idle (or unreachable) hub and run()'s own cooldown_s. Small dict for the tick
    log: {"recycled": bool, "why": str}."""
    source = getattr(settings, "source", None)
    block = mailbox_client.config_block({"AGENTFLOW_CONFIG": str(source)} if source else {})
    if not block.get("serve_bind"):
        return {"recycled": False, "why": "no serve_bind - this install hosts no hub"}
    read = getattr(seams, "hub_health", None) or mailbox_http.health
    health = read(mailbox_http.serve_url(source)) or {}
    mgr = _observe_and_request(block, settings, state, now, health)
    try:                                              # the manager's history slot
        mailbox_manager.history_digests(
            mailbox_client._expand(block.get("store") or ""), now,
            mailbox_manager.retention_of(block))
    except Exception:                                                # noqa: BLE001
        pass                                        # a digest never stalls the tick
    wanted = mgr.get("recycle_requested_at")
    if wanted and mgr.get("recycle_consumed_at") != wanted:
        cool = mailbox_manager.retention_of(block).cooldown_s
        last = (state.get("mailbox_recycle") or {}).get("wedge_at")
        if mailbox_manager._age_s(wanted, now) > cool:      # an old request is no reason
            mgr["recycle_consumed_at"] = wanted
            return {"recycled": False, "why": "wedge request expired"}
        if last and mailbox_manager._age_s(last, now) < cool:
            return {"recycled": False, "why": "wedge recycle cooling down"}
        if health and not is_idle(health, now):             # {} = unreachable = the wedge
            return {"recycled": False, "why": "wedge requested but hub busy"}
        mgr["recycle_consumed_at"] = wanted        # one attempt per request
        state["mailbox_recycle"] = {**(state.get("mailbox_recycle") or {}),
                                    "wedge_at": now.isoformat()}
        return {"recycled": restart(TASK, seams, now),
                "why": f"mailbox manager reported wedged at {wanted}"}
    row = doctor._hub_staleness_row(health, getattr(seams, "git", None))
    if row is None:
        return {"recycled": False, "why": "no code_commit to compare"}
    fresh, detail = row
    if fresh:
        return {"recycled": False, "why": detail}
    if not is_idle(health, now):
        return {"recycled": False, "why": f"stale but busy ({detail})"}
    disk = _disk_head(seams)
    if disk and (state.get("mailbox_recycle") or {}).get("commit") == disk:
        return {"recycled": False, "why": f"already recycled for {disk[:10]}"}
    state["mailbox_recycle"] = {**(state.get("mailbox_recycle") or {}),
                                "commit": disk, "at": now.isoformat()}
    if restart(TASK, seams, now):
        return {"recycled": True, "why": detail}
    update._notify_once(state, seams, "mailbox_recycle_unconfirmed", disk or "unknown",
        Message(sender=messages.sender_of(settings), category="alert",
                what=f"{TASK} recycle unconfirmed",
                affects="the restart could not be confirmed - the hub may still serve "
                        f"{str(health.get('code_commit') or '')[:10]} (disk {disk[:10]})",
                reply="restart the AgentFlow Mailbox task by hand"))
    return {"recycled": False, "why": f"recycle unconfirmed ({detail})"}
