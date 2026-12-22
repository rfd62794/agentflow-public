"""disk_guard: the admission side of the disk-pressure tiers
(Disk_Admission_Guard_Directive - the disk analog of resources.enough_ram).

admit() gates byte-spenders: under [janitor.disk] guard = true a `critical`
reading refuses a worktree/venv/upload/recording/session with an actionable
why; `aggressive` admits but names the free space; an unreadable probe fails
OPEN and logs one errors line. guard = false admits everything.

alert() mails the overseer once per alert_cooldown_minutes at critical; the
stamp lives in <state_dir>/janitor/disk_alert.json (mail only - Telegram is
off). maybe_pause() ([janitor.disk] auto_pause) pauses dispatch at critical
through oversight.power only when may_set_power lets "disk-guard" write,
mailing instead when not, and records the previous mode in
disk_paused_from.json; at ok it restores it only while the live record is
still paused-by-disk-guard - never a mode a human set.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from pathlib import Path

from agentflow_loop import disk_pressure as dp

log = logging.getLogger(__name__)

SET_BY = "disk-guard"
DEFAULT_COOLDOWN_MINUTES = 60.0


def _truth(v) -> bool:
    return v.strip().lower() in ("1", "true", "yes", "on") \
        if isinstance(v, str) else bool(v)


def _disk_table(settings) -> dict:
    """The raw [janitor.disk] table; dp.config() resolves only the tier bounds."""
    raw = getattr(settings, "janitor", None) or {}
    disk = raw.get("disk") if isinstance(raw, dict) else getattr(raw, "disk", None)
    return dict(disk) if isinstance(disk, dict) else {}


def _read_volumes(_volume):
    """hardware_health_io's volume table - janitor_disk's seam shape."""
    from agentflow_loop import hardware_health_io
    return hardware_health_io.read_volumes()


def _age_s(now, value) -> float | None:
    """Seconds between now and an iso timestamp (None when unreadable);
    aware/naive pairs compare naive-local."""
    try:
        then = datetime.fromisoformat(str(value))
        return (now.replace(tzinfo=None) - then.replace(tzinfo=None)).total_seconds()
    except (TypeError, ValueError, AttributeError):
        return None


def _load_json(path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return dict(data) if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_json(path, data: dict) -> None:
    try:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _mail_once(settings, key: str, text: str, topic: str, now, seams, *,
               cooldown_min=None, state_name: str = "disk_alert.json") -> None:
    """One mail, stamped under `key` so a resend inside the cooldown is
    suppressed (a failed send is not stamped). Inert without send_mail.
    `cooldown_min` overrides [janitor.disk] alert_cooldown_minutes;
    `state_name` moves the stamp file for a caller that is not disk."""
    send = getattr(seams, "send_mail", None)
    if send is None:
        return                                          # inert - never probe
    if cooldown_min is None:
        try:
            cooldown_min = float(_disk_table(settings).get("alert_cooldown_minutes"))
        except (TypeError, ValueError):
            cooldown_min = 0.0
    try:
        cooldown = float(cooldown_min)
    except (TypeError, ValueError):
        cooldown = 0.0
    cooldown = (cooldown if cooldown > 0 else DEFAULT_COOLDOWN_MINUTES) * 60.0
    path = Path(settings.state_dir) / "janitor" / state_name
    state = _load_json(path)
    age = _age_s(now, state.get(key))
    if age is not None and age < cooldown:
        return
    try:
        from agentflow_loop import hardware_alerts
        to = hardware_alerts._overseer_actor(settings) or "all"
        sent = send(settings, to, text, topic)
    except Exception:                                                    # noqa: BLE001
        sent = False
    if sent:
        state[key] = now.isoformat()
        _save_json(path, state)


def admit(settings, what: str, *, free_reader=None, now=None) -> tuple[bool, str]:
    """(ok, why) for a byte-spender about to create `what`."""
    if not _truth(_disk_table(settings).get("guard")):
        return True, "disk guard off"
    cfg = dp.config(settings)
    free = dp.free_gb(cfg["volume"], free_reader or _read_volumes)
    if free is None:
        log.warning("disk_guard: %s unreadable - %s admitted (fail open)",
                    cfg["volume"], what)
        return True, f"disk free on {cfg['volume']} unreadable - {what} admitted"
    t = dp.tier(free, cfg)
    if t == "critical":
        return False, (f"refused: {cfg['volume']} has {free:.1f} GB free "
                       f"(floor {cfg['critical_gb']:g} GB); run: agentflow "
                       "janitor --kind disk_pressure")
    if t == "aggressive":
        return True, f"low disk: {free:.1f} GB free"
    return True, ""


def alert(settings, tier: str, free_gb, now, seams) -> None:
    """One mail per cooldown at critical - the guard's only always-on act."""
    if tier != "critical" or not _truth(_disk_table(settings).get("alert", True)):
        return
    now = now or datetime.now().astimezone()
    volume = dp.config(settings)["volume"]
    _mail_once(settings, "alert_at",
               f"disk critical: {volume} {float(free_gb):.1f} GB free; guard "
               "refusing new worktrees/venvs/uploads",
               f"disk-guard-{volume.rstrip(':/\\')}", now, seams)


def _by_guard(rec: dict) -> bool:
    """True when disk-guard wrote the record: set_by_actor="disk-guard" or
    set_by="mcp:disk-guard"."""
    return (rec.get("set_by_actor") == SET_BY
            or str(rec.get("set_by") or "").endswith(SET_BY))


def maybe_pause(settings, now, seams) -> None:
    """auto_pause's half: pause at critical under the power authority (mail
    instead when disk-guard may not write); restore at ok only a paused
    record disk-guard wrote."""
    now = now or datetime.now().astimezone()
    reader = getattr(seams, "disk_free_gb", None)
    if reader is None:
        return                                          # inert - never probe
    cfg = dp.config(settings)
    free = dp.free_gb(cfg["volume"], reader)
    t = dp.tier(free, cfg)
    rec_fn = getattr(seams, "power_raw", None)
    set_fn = getattr(seams, "set_power", None)
    state_path = Path(settings.state_dir) / "janitor" / "disk_paused_from.json"
    if t == "ok":
        prev = str(_load_json(state_path).get("mode") or "")
        if not prev:
            return
        rec = rec_fn(settings, now) if rec_fn else None
        ours = isinstance(rec, dict) and rec.get("mode") == "paused" \
            and _by_guard(rec)
        if rec_fn and set_fn and ours:
            res = set_fn(settings, prev, actor=SET_BY,
                         reason=f"disk-guard: tier ok - restoring {prev}", now=now)
            if not (isinstance(res, dict) and "error" in res):
                _save_json(state_path, {})
        else:
            _save_json(state_path, {})  # not ours to restore - drop the stale marker
        return
    if t != "critical" or not _truth(_disk_table(settings).get("auto_pause")):
        return
    cur_fn = getattr(seams, "power_current", None)
    may_fn = getattr(seams, "may_set_power", None)
    if cur_fn is None or may_fn is None or set_fn is None:
        return                                          # inert - cannot decide or act
    current = str(cur_fn(settings, now) or "")
    if current == "paused":
        return                                          # already paused - ours or a human's
    try:
        allowed = bool(may_fn(settings, SET_BY))
    except Exception:                                                    # noqa: BLE001
        allowed = False
    if allowed:
        res = set_fn(settings, "paused", actor=SET_BY,
                     reason=f"disk critical: {free:.1f} GB free", now=now)
        if not (isinstance(res, dict) and "error" in res):
            _save_json(state_path, {"mode": current or "normal",
                                    "at": now.isoformat()})
        return
    _mail_once(settings, "pause_mail_at",
               f"disk critical: {cfg['volume']} {free:.1f} GB free; disk-guard "
               "may not pause dispatch (not in [power] setters)",
               f"disk-guard-pause-{cfg['volume'].rstrip(':/\\')}", now, seams)
