"""hardware_alerts: debounced alerting and the opt-in rest policy
(Hardware_Health_Alerts_And_Rest_Directive, phase 3).

evaluate() folds new hardware-health ledger rows (and the privileged
file while fresh) into debounce state under state_dir - a warn/fail
holds after HOLD_SAMPLES consecutive rows, a held finding clears after
CLEAR_SAMPLES clean ones - and, only under `[hardware.rest] enabled`
(or the profile's auto_rest), picks at most one rest action per pass:
held fail -> `power.set_checked()` for the profile's rest_power_mode
(default `low`) for rest_hours as the install's overseer actor, once
per cooldown; thermal needs the sustained-hot window; `free_gb` rests
only when the system volume is low. Never `paused`, never over `gaming`,
never over a manual record; a detected game releases a rest record this
module wrote so auto-gaming can still engage. Held warn(s) with no held
fail halve the agent ceiling through agent_cap(); `[hardware.rest]
quiet_hours` pins it to 1; the profile's max_concurrent_agents caps it.

Mail and every report line carry counts only - never raw event text.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, time as dt_time
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import games, hardware_health, hardware_laptop, \
    ledgers, power

STATE_FILE = "hardware-alerts.json"
PRIVILEGED_FILE = "hardware-privileged.json"
PRIV_STALE_H = 24.0

HOLD_SAMPLES = 2          # consecutive warn/fail rows before a finding alerts
CLEAR_SAMPLES = 2         # consecutive clean rows before a held finding clears
RESEND_HOURS = 24         # at most one mail per finding id per 24 h
RECIPIENTS = ("robert-claude-laptop", "all")
SET_BY = "hardware-alerts"
PRIVILEGED_ID = "disk_privileged"

# A resolved rest mode that would raise power or fight a game collapses to
# `low`; `paused` is refused outright - nothing automated may ever set it.
_REST_FALLBACK = "low"
_NO_REST_MODES = frozenset({"gaming", "max", "full", "normal", "overseer"})
# Thermal fails must first hold the profile's sustained-hot window.
_SUSTAIN_IDS = frozenset({"thermal_zones", "gpu_thermal"})
_SEV_RANK = {"ok": 0, "warn": 1, "fail": 2}


_truth = hardware_laptop._truth       # on-words read the profile's way


def _parse_dt(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _age_s(a, b) -> float | None:
    """a - b in seconds; aware/naive pairs compare naive-local."""
    if a is None or b is None:
        return None
    try:
        return (a - b).total_seconds()
    except TypeError:
        return (a.replace(tzinfo=None) - b.replace(tzinfo=None)).total_seconds()


def _rest_cfg(settings) -> dict:
    cfg = getattr(settings, "hardware", None)
    rest = cfg.get("rest") if isinstance(cfg, dict) else None
    return dict(rest) if isinstance(rest, dict) else {}


def _num(cfg: dict, key: str, default: float) -> float:
    """[hardware.rest] numbers - its own key space, not the thresholds table."""
    try:
        return float(cfg.get(key, default))
    except (TypeError, ValueError):
        return default


def _install(settings) -> str:
    return str(getattr(settings, "name", "") or "").strip() or "unknown"


def _window(raw: str) -> tuple[dt_time, dt_time] | None:
    """`13:00-16:00` -> (start, end); equal ends invalid (admission's rule)."""
    try:
        a, b = str(raw).strip().split("-")
        start, end = (datetime.strptime(x.strip(), "%H:%M").time()
                      for x in (a, b))
        return None if start == end else (start, end)
    except (ValueError, AttributeError):
        return None


def _in_window(win, now) -> bool:
    if win is None or now is None:
        return False
    t = now.time()
    return win[0] <= t < win[1] if win[0] <= win[1] else t >= win[0] or t < win[1]


def _state_path(settings) -> Path:
    return Path(settings.state_dir) / STATE_FILE


def _load_state(settings) -> dict:
    try:
        data = json.loads(_state_path(settings).read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("findings"), dict):
            return data
    except (OSError, ValueError, AttributeError):
        pass
    return {"findings": {}, "rest": {}, "processed": 0}


def _save_state(settings, state: dict) -> None:
    try:
        path = _state_path(settings)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _rows(settings) -> list:
    try:
        records, _bad = ledgers.read(settings.state_dir,
                                     hardware_health.LEDGER_NAME)
    except Exception:                                                # noqa: BLE001
        return []
    return [r for r in records if isinstance(r, dict)]


def _profile(settings, seams):
    fn = getattr(seams, "profile", None) or hardware_health.profile
    try:
        return fn(settings)
    except Exception:                                                # noqa: BLE001
        return None


def _assess(seams, settings, row) -> list:
    """One row -> findings via the profile's hardware_health.thresholds."""
    fn = getattr(seams, "assess", None)
    try:
        if fn is not None:
            return list(fn(settings, row) or [])
        return hardware_health.assess(
            row, hardware_health.thresholds(settings, row))
    except Exception:                                                # noqa: BLE001
        return []


def _privileged(settings) -> tuple[list, datetime | None]:
    """The collector's {v, at, disks} -> (findings, at); absent is ([], None)."""
    try:
        data = json.loads((Path(settings.state_dir) / PRIVILEGED_FILE)
                          .read_text(encoding="utf-8"))
    except (OSError, ValueError, AttributeError):
        return [], None
    if not isinstance(data, dict) or not isinstance(data.get("disks"), list):
        return [], None
    out = []
    for i, disk in enumerate(data["disks"]):
        if not isinstance(disk, dict):
            continue
        health = str(disk.get("health") or "")
        if health.lower() in ("", "healthy"):
            continue
        sev = "warn" if health.lower() == "warning" else "fail"
        parts = f"disk{i}: HealthStatus {health}"
        for k, u in (("temp_c", "C"), ("wear_pct", "%"),
                     ("power_on_hours", "h")):
            v = disk.get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                parts += f", {k.split('_')[0]} {v:g}{u}"
        out.append({"id": PRIVILEGED_ID, "severity": sev, "message": parts})
    if not out:
        out = [{"id": PRIVILEGED_ID, "severity": "ok",
                "message": f"privileged disks: {len(data['disks'])} healthy"}]
    return out, _parse_dt(data.get("at"))


def _fold(fin: dict, assessed: list, ts: datetime, events: list) -> None:
    """Fold a sample's findings into the debounce state; transitions append
    to `events`."""
    worst, msg = {}, {}
    for f in assessed:
        fid, sev = str(f.get("id") or ""), str(f.get("severity") or "ok")
        sev = sev if sev in _SEV_RANK else "ok"
        if fid and _SEV_RANK[sev] >= _SEV_RANK[worst.get(fid, "ok")]:
            worst[fid], msg[fid] = sev, str(f.get("message") or "")
    for fid, sev in worst.items():
        e = fin.setdefault(fid, {"streak": 0, "clear_streak": 0, "hold": "",
                                 "severity": "ok", "message": "", "since": "",
                                 "held_since": "", "sent_at": ""})
        e.update(message=msg.get(fid) or e["message"], severity=sev)
        if sev in ("warn", "fail"):
            if not e.get("streak"):
                e["since"] = ts.isoformat()
            e["streak"] = int(e.get("streak") or 0) + 1
            e["clear_streak"] = 0
            if e["streak"] >= HOLD_SAMPLES:
                if not e.get("hold"):
                    e["hold"] = sev
                    e["held_since"] = ts.isoformat()
                    events.append({"kind": "held", "id": fid,
                                   "severity": sev, "message": e["message"]})
                elif sev == "fail" and e.get("hold") == "warn":
                    e["hold"] = "fail"
                    events.append({"kind": "held", "id": fid,
                                   "severity": "fail",
                                   "message": e["message"]})
        else:
            e["streak"] = 0
            e["since"] = ""
            if e.get("hold"):
                e["clear_streak"] = int(e.get("clear_streak") or 0) + 1
                if e["clear_streak"] >= CLEAR_SAMPLES:
                    events.append({"kind": "cleared", "id": fid,
                                   "severity": e["hold"], "message": ""})
                    e["hold"] = ""
                    e["held_since"] = ""
                    e["clear_streak"] = 0


def _alert_line(ev: dict) -> str:
    """The line mail, the digest and `agentflow health` all carry."""
    return f"hardware {ev['severity']} {ev['id']}: {ev['message']}"


def _overseer_actor(settings) -> str:
    """The install's overseer mailbox identity; empty when it names none."""
    try:
        from directive_queue_mcp import identity
        from agentflow_loop import config as loop_config
        actors = identity.actors(loop_config.REPO_ROOT,
                                 str(getattr(settings, "name", "") or ""))
        overseers = sorted(a for a in actors if "overseer" in a.split("-"))
        return overseers[0] if overseers else ""
    except Exception:                                                # noqa: BLE001
        return ""


def _send_mail(settings, to: str, text: str, topic: str) -> bool:
    """One mailbox send, fail-soft; mail problems never raise into evaluate."""
    from directive_queue_mcp import mailbox_client
    actor = _overseer_actor(settings) or _install(settings)
    try:
        s = mailbox_client.settings(actor=actor)
        if s.problems or not s.hubs or not s.token_file:
            return False
        mailbox_client.send(
            s.hubs, mailbox_client.token(s.token_file), s.agent, to, text,
            topic=topic,
            **mailbox_client.signature(s.agent, to, text, kind="fyi"))
        return True
    except Exception:                                                # noqa: BLE001
        return False


def _mail_held(settings, seams, ev: dict, line: str, entry: dict, now) -> None:
    fn = getattr(seams, "send_mail", None) or _send_mail
    topic = f"hardware-{_install(settings)}-{ev['id']}"[:80]
    for to in RECIPIENTS:
        try:
            if fn(settings, to, line, topic):
                entry["sent_at"] = now.isoformat()
        except Exception:                                            # noqa: BLE001
            pass


def _rest_enabled(settings, rest: dict, prof) -> bool:
    """Opt-in only: [hardware.rest] enabled, or the profile's auto_rest."""
    if _truth(rest.get("enabled")):
        return True
    return bool(getattr(prof, "auto_rest", False))


def _rest_mode(settings, prof) -> str:
    """The profile's rest_power_mode; raising/game-fighting modes collapse
    to `low`, `paused` is empty - never set automatically."""
    raw = str(getattr(prof, "rest_power_mode", "") or "") or _REST_FALLBACK
    if raw == "paused":
        return ""
    try:
        known = set(power.known_modes(settings))
    except Exception:                                                # noqa: BLE001
        known = set(power.MODES)
    if raw in _NO_REST_MODES or raw not in known:
        raw = _REST_FALLBACK
    return raw


def _rest_cooldown_s(rest: dict, prof) -> float:
    if rest.get("cooldown_minutes") is not None:
        return max(0.0, _num(rest, "cooldown_minutes", 20.0)) * 60.0
    return max(0.0, float(getattr(prof, "rest_cooldown_minutes", 20) or 20)) * 60.0


def _quiet_window(rest: dict, prof):
    raw = rest["quiet_hours"] if "quiet_hours" in rest \
        else getattr(prof, "quiet_hours", "") or ""
    return _window(raw)


def _seam_call(seams, name, fallback, *args):
    fn = getattr(seams, name, None) or fallback
    try:
        return fn(*args)
    except Exception:                                                # noqa: BLE001
        return None


def _rest(settings, seams, prof, fails: dict, now, state: dict) -> dict:
    """The rest-policy action for a held fail: one write per pass/cooldown;
    manual, gaming or unauthorized power state always wins."""
    rest_cfg = _rest_cfg(settings)
    fid = sorted(fails)[0]
    entry = fails[fid]
    skip = lambda why: {"kind": "rest", "status": "skipped", "finding": fid,
                        "why": why}                                    # noqa: E731
    if not _rest_enabled(settings, rest_cfg, prof):
        return skip("rest policy disabled")
    mode = _rest_mode(settings, prof)
    if not mode:
        return skip("resolved rest mode is `paused`, never set automatically")
    if fid in _SUSTAIN_IDS:
        sustain = float(getattr(prof, "thermal_hot_sustain_minutes", 5) or 5)
        held_age = _age_s(now, _parse_dt(entry.get("since")))
        if held_age is not None and held_age < sustain * 60.0:
            return skip(f"{fid} has not held for the {sustain:g}-min "
                        "sustained-hot window")
    if str(_seam_call(seams, "power_current", power.current,
                      settings, now) or "normal") == "gaming":
        return skip("gaming mode is active - the rest policy never fights it")
    game = _game_reason(seams, settings)
    if game:
        return skip(f"a game is detected ({game}) - rest stands down")
    rec = _seam_call(seams, "power_raw", power.read_raw, settings, now)
    if isinstance(rec, dict) and rec.get("set_by") != SET_BY:
        who = str(rec.get("set_by_actor") or rec.get("set_by") or "someone")
        return skip(f"a manual power setting by {who} is left alone")
    if isinstance(rec, dict) and rec.get("mode") == mode \
            and (_age_s(_parse_dt(rec.get("until")), now) or 0) > 0:
        return {"kind": "rest", "status": "holding", "finding": fid,
                "mode": mode, "until": rec.get("until") or ""}
    rest_state = state.setdefault("rest", {})
    cooldown = _rest_cooldown_s(rest_cfg, prof)
    since_last = _age_s(now, _parse_dt(rest_state.get("last_at")))
    if since_last is not None and since_last < cooldown:
        return skip(f"inside the {cooldown / 60.0:g}-min rest cooldown")
    hours = max(0.25, _num(rest_cfg, "rest_hours", 2.0))
    reason = (f"hardware-alerts: {fid} held {entry.get('hold') or 'fail'} - "
              f"resting {mode} for {hours:g}h ([hardware.rest] enabled)")
    try:
        result = (getattr(seams, "set_power", None) or power.set_checked)(
            settings, mode, for_=timedelta(hours=hours), set_by=SET_BY,
            actor=_seam_call(seams, "overseer_actor", _overseer_actor,
                             settings) or "", reason=reason, now=now)
    except Exception as exc:                                         # noqa: BLE001
        return skip(f"power write failed: {type(exc).__name__}: {exc}")
    if not isinstance(result, dict) or "error" in result:
        return skip(str(result.get("error") if isinstance(result, dict)
                        else "no result"))
    rec = _seam_call(seams, "power_raw", power.read_raw, settings, now) or {}
    rest_state["last_at"] = now.isoformat()
    rest_state["mode"] = mode
    rest_state["until"] = str(rec.get("until") or "")
    return {"kind": "rest", "status": "set", "finding": fid, "mode": mode,
            "for_hours": hours, "until": str(rec.get("until") or "")}


def _game_reason(seams, settings) -> str:
    """'' when no game looks active, else the reason (games.game_active)."""
    act = _seam_call(seams, "game_active", games.game_active, settings)
    if isinstance(act, (tuple, list)):
        return str(act[1] or "detected") if act and act[0] else ""
    return "detected" if act else ""


def _game_release(settings, seams, now, rec) -> dict | None:
    """A detected game beats a rest record we wrote: clear it through the
    public setter so auto_game_step's manual-record guard lets gaming in."""
    if not (isinstance(rec, dict) and rec.get("set_by") == SET_BY):
        return None
    game = _game_reason(seams, settings)
    if not game:
        return None
    try:
        res = (getattr(seams, "set_power", None) or power.set_checked)(
            settings, "normal", set_by=SET_BY, now=now,
            actor=_seam_call(seams, "overseer_actor", _overseer_actor,
                             settings) or "",
            reason=f"hardware-alerts: game detected ({game}) - releasing "
                   "the rest")
    except Exception as exc:                                         # noqa: BLE001
        res = {"error": f"{type(exc).__name__}: {exc}"}
    if isinstance(res, dict) and "error" not in res:
        return {"kind": "rest_release", "status": "released",
                "was": str(rec.get("mode") or "?")}
    return {"kind": "rest_release", "status": "skipped",
            "why": str(res.get("error") if isinstance(res, dict)
                     else "no result")}


def _configured_cap(settings) -> int:
    limits = getattr(settings, "limits", None)
    try:
        return int(getattr(limits, "max_concurrent_agents", 0) or 0)
    except (TypeError, ValueError):
        return 0


def default_seams() -> SimpleNamespace:
    return SimpleNamespace(
        profile=hardware_health.profile, game_active=games.game_active,
        assess=None, send_mail=_send_mail, set_power=power.set_checked,
        power_raw=power.read_raw, power_current=power.current,
        overseer_actor=_overseer_actor)


def evaluate(settings, now=None, *, seams=None) -> dict:
    """Fold new health rows into the debounce state, mail held findings once
    per id per 24 h, and pick at most one rest action."""
    now = now or datetime.now().astimezone()
    seams = seams or default_seams()
    out = {"findings": [], "action": None, "lines": [], "mailed": []}
    if getattr(settings, "state_dir", None) is None:
        return out
    rows = _rows(settings)
    state = _load_state(settings)
    fin = state.setdefault("findings", {})
    prof = _profile(settings, seams)
    events: list[dict] = []
    last_assessed: list | None = None

    seen = min(int(state.get("processed") or 0), len(rows))  # pruned restarts
    for row in rows[seen:]:
        last_assessed = _assess(seams, settings, row)
        _fold(fin, last_assessed, _parse_dt(row.get("ts")) or now, events)
    state["processed"] = len(rows)

    priv, priv_at = _privileged(settings)
    priv_age = _age_s(now, priv_at)
    fresh_priv = priv and priv_age is not None \
        and priv_age <= PRIV_STALE_H * 3600.0
    if fresh_priv and priv_at.isoformat() != str(state.get("priv_at") or ""):
        _fold(fin, priv, priv_at, events)
        state["priv_at"] = priv_at.isoformat()
    elif not fresh_priv and (fin.get(PRIVILEGED_ID) or {}).get("hold"):
        _fold(fin, [{"id": PRIVILEGED_ID, "severity": "ok",
                     "message": "privileged collector data is stale or "
                                "absent"}], now, events)
        state["priv_at"] = ""

    for ev in events:
        if ev["kind"] != "held":
            out["lines"].append(f"hardware ok {ev['id']}: cleared after "
                                f"{CLEAR_SAMPLES} clean samples")
            continue
        line = _alert_line(ev)
        out["lines"].append(line)
        entry = fin[ev["id"]]
        since_sent = _age_s(now, _parse_dt(entry.get("sent_at")))
        if since_sent is None or since_sent >= RESEND_HOURS * 3600.0:
            _mail_held(settings, seams, ev, line, entry, now)
            if entry.get("sent_at"):               # stamped only on a real send
                out["mailed"].append(ev["id"])

    assessed = last_assessed if last_assessed is not None \
        else (_assess(seams, settings, rows[-1]) if rows else [])
    if fresh_priv:
        assessed = [f for f in assessed if f.get("id") != PRIVILEGED_ID] + priv
    out["findings"] = [
        {"id": f.get("id"), "severity": f.get("severity"),
         "message": f.get("message"),
         "held": bool((fin.get(str(f.get("id") or "")) or {}).get("hold"))}
        for f in assessed]

    held = lambda sev: {f: e for f, e in fin.items() if e.get("hold") == sev}  # noqa: E731
    fails, warns = held("fail"), held("warn")
    if "free_gb" in fails:                       # only the system drive rests
        sys_vol = f"volume {os.environ.get('SystemDrive') or 'C:'}"
        if not any(f.get("id") == "free_gb" and f.get("severity") == "fail"
                   and sys_vol in str(f.get("message") or "")
                   for f in assessed):
            fails.pop("free_gb")
    rec = _seam_call(seams, "power_raw", power.read_raw, settings, now)
    release = _game_release(settings, seams, now, rec)
    if release is not None:
        out["action"] = release
    elif fails:
        out["action"] = _rest(settings, seams, prof, fails, now, state)
    elif warns and _rest_enabled(settings, _rest_cfg(settings), prof):
        out["action"] = {"kind": "cap_agents",
                         "limit": max(1, _configured_cap(settings) // 2),
                         "findings": sorted(warns)}

    _save_state(settings, state)
    return out


def hardware_lines(settings, now=None) -> list[str]:
    """The alert lines `evaluate` mails plus active rest/quiet state."""
    now = now or datetime.now().astimezone()
    if getattr(settings, "state_dir", None) is None:
        return []
    fin = _load_state(settings).get("findings") or {}
    lines = [f"hardware {e['hold']} {fid}: {e.get('message') or ''}"
             for fid, e in sorted(fin.items()) if e.get("hold")]
    rec = _seam_call(default_seams(), "power_raw", power.read_raw, settings, now)
    if isinstance(rec, dict) and rec.get("set_by") == SET_BY:
        lines.append(f"hardware: resting {rec.get('mode')} until "
                     f"{rec.get('until') or 'unknown'}")
    rest_cfg = _rest_cfg(settings)
    prof = _profile(settings, default_seams())
    if _rest_enabled(settings, rest_cfg, prof) \
            and _in_window(_quiet_window(rest_cfg, prof), now):
        lines.append("hardware: quiet window - agent slots capped at 1")
    return lines


def history_lines(settings, days: int = 7, now=None) -> list[str]:
    """`agentflow hardware history`: one trend line per ledger day."""
    now = now or datetime.now().astimezone()
    try:
        days = max(1, int(days))
    except (TypeError, ValueError):
        days = 7
    cutoff = now.date() - timedelta(days=days - 1)
    per_day: dict = {}
    for row in _rows(settings):
        ts = _parse_dt(row.get("ts"))
        if ts is None or ts.date() < cutoff:
            continue
        d = per_day.setdefault(ts.date(), {})
        zones = row.get("zones_c") or {}
        zone_max = max((z for z in zones.values()
                        if isinstance(z, (int, float))), default=None)
        if zone_max is not None:
            d["max_zone"] = max(d.get("max_zone", zone_max), zone_max)
        perf, unexp = row.get("cpu_perf_pct"), \
            row.get("unexpected_or_power_cut_7d")
        if isinstance(perf, (int, float)):
            d["min_perf"] = min(d.get("min_perf", perf), perf)
        free = [v.get("free_gb") for v in (row.get("volumes") or [])
                if isinstance(v.get("free_gb"), (int, float))]
        if free:
            d["min_free"] = min(d.get("min_free", min(free)), min(free))
        if isinstance(unexp, int):
            d["max_unexp"] = max(d.get("max_unexp", unexp), unexp)

    def fmt(value, unit=""):
        return f"{value:g}{unit}" if value is not None else "unknown"
    return [
        f"{day}  max_zone {fmt(d.get('max_zone'), 'C')}  "
        f"min_cpu {fmt(d.get('min_perf'), '%')}  "
        f"free_gb {fmt(d.get('min_free'))}  "
        f"shutdowns {fmt(d.get('max_unexp'))}"
        for day, d in sorted(per_day.items())]


def agent_cap(settings, now=None) -> int:
    """The dispatch gate's effective ceiling: the configured limit, tightened
    by the profile cap, a held warn's half-cap and the quiet pin when the
    rest policy is enabled. Never raises, never throws."""
    configured = _configured_cap(settings)
    if configured <= 0:
        return configured
    now = now or datetime.now().astimezone()
    try:
        rest_cfg = _rest_cfg(settings)
        prof = _profile(settings, default_seams())
        if not _rest_enabled(settings, rest_cfg, prof):
            return configured
        cap = configured
        prof_cap = getattr(prof, "max_concurrent_agents", None)
        if prof_cap:
            cap = min(cap, int(prof_cap))
        if _in_window(_quiet_window(rest_cfg, prof), now):
            cap = min(cap, 1)
        fin = (_load_state(settings).get("findings") or {}) \
            if getattr(settings, "state_dir", None) is not None else {}
        held = [e for e in fin.values() if e.get("hold")]
        if held and not any(e.get("hold") == "fail" for e in held):
            cap = min(cap, max(1, _configured_cap(settings) // 2))
        return max(0, cap)
    except Exception:                                                # noqa: BLE001
        return configured
