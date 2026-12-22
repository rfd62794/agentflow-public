"""The whole picture: scan every source, apply the pause rule, render for chat."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import claude as claude_mod
from . import code_version
from . import devin as devin_mod
from . import devin_sessions as devin_sessions_mod
from . import lane_blocks as lane_blocks_mod
from . import openclaw as openclaw_mod
from . import policy
from . import snapshots as snapshots_mod
from .claude import Limit, Usage
from .weights import DEFAULT_WEIGHTS, family

SPANS = {"24h": timedelta(hours=24), "7d": timedelta(days=7)}


def _seam(seams, name):
    if isinstance(seams, dict):
        return seams.get(name)
    return getattr(seams, name)


def _iso(dt):
    return dt.isoformat() if dt is not None else None


def _back(iso: str) -> str:
    """A reset in local time, with the date when it is not today: "00:00" alone
    read as tonight for a window that reset days later, in another zone."""
    dt = _parse_dt(iso)
    return _when(dt.astimezone().isoformat()) if dt is not None else ""


def _parse_dt(value):
    try:
        return datetime.fromisoformat(str(value)) if value else None
    except (TypeError, ValueError):
        return None


def _hhmm(iso: str) -> str:
    return datetime.fromisoformat(iso).strftime("%H:%M")


def _when(iso: str) -> str:
    """'14:20' when the reset is today, else 'Fri 26 Sep 14:20'."""
    dt = _parse_dt(iso)
    if dt is None:
        return ""
    today = datetime.now().astimezone().date()
    return dt.strftime("%H:%M") if dt.date() == today else dt.strftime("%a %d %b %H:%M")


def _fmt_units(u: float) -> str:
    if u >= 1e9:
        return f"{u / 1e9:.1f}B"
    if u >= 1e6:
        return f"{u / 1e6:.1f}M"
    if u >= 1e3:
        return f"{u / 1e3:.1f}K"
    return f"{u:.0f}"


def _snapshots(path) -> list[tuple[datetime, dict]]:
    """plan-usage.jsonl entries with parsed ts, oldest first."""
    if not path:
        return []
    out = []
    for entry in snapshots_mod.read(path):
        ts = _parse_dt(entry.get("ts"))
        if ts is not None:
            out.append((ts.astimezone(), entry))
    return out


def _session_rows(usages) -> list[dict]:
    """Per-session rollup: units, messages, dominant family and kind, share of
    the window, and the fire count for loop rows (distinct scheduledTaskId/cron
    values, else the row count). Sorted by units, desc."""
    agg: dict[str, dict] = {}
    for u in usages:
        key = u.session_id or "?"
        a = agg.setdefault(key, {"session_id": key, "project": u.project,
                                 "units": 0.0, "messages": 0,
                                 "fam_units": {}, "kinds": {}, "tasks": set()})
        a["units"] += u.units
        a["messages"] += 1
        fam = family(u.model)
        a["fam_units"][fam] = a["fam_units"].get(fam, 0.0) + u.units
        a["kinds"][u.kind] = a["kinds"].get(u.kind, 0) + 1
        if u.task:
            a["tasks"].add(u.task)
    total = sum(a["units"] for a in agg.values())
    rows = []
    for a in agg.values():
        kind = max(a["kinds"].items(), key=lambda kv: kv[1])[0] if a["kinds"] else "interactive"
        row = {"session_id": a["session_id"], "project": a["project"],
               "family": max(a["fam_units"].items(), key=lambda kv: kv[1])[0]
               if a["fam_units"] else "sonnet",
               "kind": kind, "messages": a["messages"], "units": a["units"],
               "share": (a["units"] / total) if total else 0.0}
        if kind == "loop":
            row["fires"] = len(a["tasks"]) or a["messages"]
        rows.append(row)
    rows.sort(key=lambda r: -r["units"])
    return rows


def _window_ledger(name: str, span: timedelta, latest, fresh: bool,
                   usages, cap: float | None, block, now: datetime) -> tuple[dict, list]:
    """One plan window's ledger (spec L3). Official pct + resets_at while the
    newest snapshot is fresh; otherwise the estimate from calibration. Window
    bounds = resets_at - span; without a snapshot the 5-hour ledger falls back
    to the estimator's current block and the 7-day one to a rolling 7 days."""
    w = (latest or {}).get(name)
    w = w if isinstance(w, dict) else {}
    resets = claude_mod._epoch(w.get("resets_at"))
    if resets is not None and resets <= now:
        resets = None                     # the window already rolled over
    official = bool(fresh and w.get("pct") is not None)
    if official:
        pct = float(w["pct"])
        start = resets - span if resets else now - span
        end = resets or now
    else:
        if resets is not None:
            start, end = resets - span, resets
        elif block is not None:
            start, end = block.start, block.end
        else:
            start, end = now - span, now
        rows_in = [u for u in usages if start <= u.ts <= min(end, now)]
        units_in = sum(u.units for u in rows_in)
        pct = (units_in / cap * 100.0) if cap else None
    rows = [u for u in usages if start <= u.ts <= min(end, now)]
    fams: dict[str, float] = {}
    for u in rows:
        fam = family(u.model)
        fams[fam] = fams.get(fam, 0.0) + u.units
    return ({"pct": pct, "official": official, "resets_at": _iso(resets),
             "start": _iso(start), "end": _iso(end), "families": fams,
             "top_sessions": _session_rows(rows)[:3]}, rows)


def _ledgers(snaps, usages, caps: dict, limits, current_block, block_cap,
             now: datetime) -> dict:
    newest = max(snaps, key=lambda t: t[0]) if snaps else None
    latest = newest[1] if newest else None
    fresh = bool(newest) and (now - newest[0]) < snapshots_mod.FRESH_AFTER
    led = {}
    week_rows = []
    for name, span in claude_mod.WINDOW_SPAN.items():
        block = current_block if name == "five_hour" else None
        cap = caps.get(name) or (block_cap if name == "five_hour" else None)
        led[name], rows = _window_ledger(name, span, latest, fresh, usages,
                                        cap, block, now)
        if name == "seven_day":
            week_rows = rows
    fams = {}
    fam_seen = {l.kind for l in limits if l.kind in DEFAULT_WEIGHTS}
    for u in week_rows:
        fam = family(u.model)
        if fam not in fams:
            fams[fam] = {"units": 0.0, "pct": None}
        fams[fam]["units"] += u.units
    for fam in fam_seen | set(caps) & set(DEFAULT_WEIGHTS):
        fams.setdefault(fam, {"units": 0.0, "pct": None})
    for fam, entry in fams.items():
        cap = caps.get(fam)
        if cap:
            entry["pct"] = entry["units"] / cap * 100.0
    led["families"] = fams
    return led


def ledger_lines(led: dict) -> list[str]:
    """The four budget lines every surface shares (5h, 7d, families, top)."""
    lines = []
    for name, label in (("five_hour", "5h"), ("seven_day", "7d")):
        l = led.get(name) or {}
        pct = l.get("pct")
        if pct is None:
            text = f"{label} no calibration yet"
        else:
            text = f"{label} {pct:.0f}%" + ("" if l.get("official") else " (est.)")
        if l.get("resets_at"):
            text += f" · resets {_when(l['resets_at'])}"
        lines.append(text)
    fams = led.get("families") or {}
    if fams:
        parts = []
        for fam, d in sorted(fams.items(), key=lambda kv: -kv[1].get("units", 0)):
            part = f"{fam} {_fmt_units(d.get('units', 0.0))}"
            if d.get("pct") is not None:
                part += f" ~{d['pct']:.0f}%"
            parts.append(part)
        lines.append("families: " + " · ".join(parts))
    tops = (led.get("seven_day") or {}).get("top_sessions") or []
    if tops:
        lines.append("top: " + " · ".join(
            f"{s['session_id'][:8]} {s['family']} {s['share'] * 100:.0f}%"
            for s in tops))
    return lines


def sessions(state: dict, now: datetime, span: str = "24h") -> list[dict]:
    """Every session in the span, by units desc (spec L5)."""
    cutoff = now - SPANS.get(span, SPANS["24h"])
    usages = []
    for e in state.get("usages", []):
        u = claude_mod.usage_from_row(e)
        if u is not None and u.ts >= cutoff:
            usages.append(u)
    return _session_rows(usages)


def render_sessions(rows: list[dict], span: str = "24h") -> str:
    if not rows:
        return f"no Claude sessions in the last {span}"
    total = sum(r["units"] for r in rows)
    lines = [f"Claude sessions, last {span} - {_fmt_units(total)} units"]
    for r in rows:
        line = (f"{r['session_id'][:12]:<12} {r['family']:<7} {r['kind']:<12} "
                f"{_fmt_units(r['units']):>7} ({r['share'] * 100:.0f}%) "
                f"{r['messages']} msgs")
        if r.get("fires"):
            line += f", {r['fires']} fires"
        if r.get("project"):
            line += f"  {r['project']}"
        lines.append(line)
    return "\n".join(lines)


def build(cfg: dict, state: dict, now: datetime, seams) -> dict:
    """Scan every source, rebuild the picture, apply the pause rule per agent.
    A reader that raises is reported as that agent with ok True and reason
    "unknown: <error>" (an unreadable source must not pause the loop)."""
    agents = []

    try:
        roots = [Path(r) for r in cfg.get("claude_roots") or []]
        weights = cfg.get("weights") or state.get("weights_fit") or DEFAULT_WEIGHTS
        claude_mod.scan(roots, state, now - claude_mod.RETENTION, weights,
                        install=str(cfg.get("install") or ""))
        usages = [u for u in (claude_mod.usage_from_row(e)
                              for e in state.get("usages", [])) if u is not None]
        lims = [Limit(ts=claude_mod.to_local(e[0]), kind=e[1],
                      reset_at=claude_mod.to_local(e[2]) if e[2] else None,
                      text=e[3], family=e[4] if len(e) > 4 else None)
                for e in state.get("limits", [])]
        # A limit later usage has already disproved no longer binds; the state
        # file keeps it for audit, only the live ones reach blocks and policy.
        lims = claude_mod.live_limits(lims, usages)
        blks = claude_mod.blocks(usages, lims)
        cap = claude_mod.capacity(state, blks, cfg.get("claude_default_capacity"))
        snaps = _snapshots(cfg.get("plan_usage_file"))
        caps = claude_mod.update_pairs(state, [s for _, s in snaps], usages, lims)
        claude_mod.fit_weights(state, [s for _, s in snaps], usages)
        current = next((b for b in blks if b.start <= now < b.end), None)
        led = _ledgers(snaps, usages, caps, lims, current, cap, now)
        week = led["seven_day"]
        weekly = {"pct": (week["pct"] / 100.0) if week["pct"] is not None else None,
                  "resets_at": _parse_dt(week["resets_at"]),
                  "official": week["official"]}
        five = led["five_hour"]
        five_hour = {"pct": (five["pct"] / 100.0) if five["pct"] is not None else None,
                     "resets_at": _parse_dt(five["resets_at"]),
                     "official": five["official"]}
        v = policy.claude(blks, lims, cap, now,
                          reserve=cfg.get("claude_reserve", 0.7),
                          weekly=weekly,
                          weekly_reserve=float(cfg.get("weekly_reserve", 0.8)),
                          five_hour=five_hour)
        week_start = now.replace(hour=0, minute=0, second=0, microsecond=0) \
            - timedelta(days=now.weekday())
        week_units = sum(u.units for u in usages if u.ts >= week_start)
        used_pct = (current.units / cap * 100) if (current is not None and cap) else None
        agents.append({"agent": "claude", "ok": v.ok, "reason": v.reason,
                       "back_at": _iso(v.back_at), "used_pct": used_pct,
                       "window_end": _iso(current.end) if current else None,
                       "week_units": week_units, "capacity": cap,
                       "estimate": not week["official"],
                       "families_paused": {f: _iso(dt) for f, dt in
                                           v.families_paused.items()},
                       "ledgers": led, "ledger_lines": ledger_lines(led)})
    except Exception as exc:
        agents.append({"agent": "claude", "ok": True,
                       "reason": f"unknown: {exc}", "back_at": None,
                       "used_pct": None, "window_end": None, "week_units": 0.0,
                       "capacity": None, "estimate": True})

    try:
        runs_file = cfg.get("devin_runs_file")
        if runs_file:
            u = devin_mod.usage(Path(runs_file), now, _seam(seams, "pid_alive"),
                                _seam(seams, "log_mtime"))
            lims = devin_mod.limits(Path(runs_file), now - timedelta(hours=24),
                                    _seam(seams, "read_tail"))
        else:
            u = {"runs_today": 0, "minutes_today": 0.0, "runs_week": 0,
                 "minutes_week": 0.0, "running": 0}
            lims = []
        sessions_db = cfg.get("devin_sessions_db")
        sess = {"available": False, "error": "no sessions db"}
        if sessions_db:
            db_path = Path(sessions_db)
            midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
            sess = devin_sessions_mod.ledger(db_path, midnight, now)
            lims = lims + devin_sessions_mod.limit_events(
                db_path, now - timedelta(hours=24))
        # The spend gates only see a devin-usage.jsonl line while it is fresh
        # (snapshots.FRESH_AFTER = 30 min, the same rule plan-usage.jsonl gets
        # for Claude): past that the run/minute ceilings are the fallback.
        snap = snapshots_mod.fresh(cfg.get("devin_usage_file"), now) \
            if cfg.get("devin_usage_file") else None
        v = policy.devin(u, lims, cfg.get("devin_ceilings") or {}, now,
                         spend=snap,
                         sources=cfg.get("devin_ceiling_sources"),
                         reserve=float(cfg.get("devin_quota_reserve", 0.8)))
        # The free view runs the same picture with the quota-percent checks
        # skipped - it opens the swe-2-* dispatch lane while the paid lane is
        # paused. `ok` keeps meaning the PAID lane; `free_ok` is additive.
        v_free = policy.devin(u, lims, cfg.get("devin_ceilings") or {}, now,
                              spend=snap,
                              sources=cfg.get("devin_ceiling_sources"),
                              reserve=float(cfg.get("devin_quota_reserve", 0.8)),
                              free_lane=True)
        free_models = tuple(cfg.get("devin_free_models") or ())
        # A recorded provider limit is reported here for DISPLAY only.
        # lane_gate.hold() (lane_blocks.json) stays the sole enforcer of it -
        # folding it into free_ok let admission._budget_hold() block before
        # lane_gate.hold() ran, which silently bypassed lane_block_dry_run
        # and --force and hid it from LaneHold classification (agy-laptop-
        # overseer review of PR #1194, 2026-12-01). A store that cannot be
        # read changes nothing.
        held = (lane_blocks_mod.active(cfg["lane_blocks_dir"], "devin:free", now)[0]
                if cfg.get("lane_blocks_dir") else None)
        free_reason = v_free.reason if held is None else f"provider limit: {held['reason']}"
        free_back = v_free.back_at if held is None else held["until"]
        snap = snap or {}
        agents.append({"agent": "devin", "ok": v.ok, "reason": v.reason,
                       "back_at": _iso(v.back_at),
                       "free_ok": v_free.ok and bool(free_models),
                       "free_reason": free_reason,
                       "free_back_at": _iso(free_back),
                       "free_blocked": held is not None,
                       "free_models": list(free_models),
                       "ceilings": cfg.get("devin_ceilings") or {},
                       "ceiling_sources": cfg.get("devin_ceiling_sources") or {},
                       "calibrated": bool(cfg.get("devin_calibrated")),
                       "limit_source": v.source, "gate": v.gate,
                       "spend_fresh": bool(snap),
                       "credits_today": snap.get("credits_today"),
                       "credits_week": snap.get("credits_week"),
                       "quota_daily_pct": None
                       if snap.get("hide_daily_quota")
                       else snap.get("daily_pct"),
                       "quota_weekly_pct": snap.get("weekly_pct"),
                       "sessions": sess, **u})
    except Exception as exc:
        agents.append({"agent": "devin", "ok": True,
                       "reason": f"unknown: {exc}", "back_at": None,
                       "ceilings": {}, "runs_today": 0, "minutes_today": 0.0,
                       "runs_week": 0, "minutes_week": 0.0, "running": 0,
                       "gate": "", "spend_fresh": False,
                       "credits_today": None, "credits_week": None,
                       "quota_daily_pct": None, "quota_weekly_pct": None,
                       "sessions": {"available": False, "error": "unknown"}})

    try:
        db = cfg.get("openclaw_db")
        rows = openclaw_mod.status(Path(db), now.astimezone(timezone.utc)) if db else []
        pools = [{**r, "resets_at": _iso(r["resets_at"])} for r in rows]
        empty = [r for r in rows if r["remaining"] <= 0]
        if not rows:
            ok, reason, back = True, ("no day pools" if db else "not configured"), None
        elif len(empty) == len(rows):
            # Tobor rotates between free providers, so he is out only when every pool is.
            first = min(empty, key=lambda r: r["resets_at"])
            ok, reason = False, "every free pool exhausted"
            back = _iso(first["resets_at"])
        elif empty:
            ok, back = True, None
            reason = "exhausted: " + ", ".join(f"{r['provider']}/{r['pool']}" for r in empty) + " (others left)"
        else:
            ok, reason, back = True, "all pools within limits", None
        agents.append({"agent": "tobor", "ok": ok, "reason": reason,
                       "back_at": back, "pools": pools})
    except Exception as exc:
        agents.append({"agent": "tobor", "ok": True,
                       "reason": f"unknown: {exc}", "back_at": None, "pools": []})

    # `code`: which pause-rule code made this picture (code_version) - a
    # reader running newer code recomputes rather than serve it.
    return {"generated_at": now.isoformat(), "code": code_version.LOADED,
            "agents": agents}


def _free_held(a: dict) -> str:
    """The suffix naming a provider-held free lane; "" when none is held."""
    if not a.get("free_blocked"):
        return ""
    until = _back(a.get("free_back_at"))
    return "; free lane blocked" + (f" until {until}" if until else "")


def render_text(status: dict) -> str:
    """For chat, one line per agent plus the plan ledgers under Claude."""
    lines = []
    for a in status.get("agents", []):
        name = a["agent"].capitalize()
        if not a.get("ok", True):
            if a.get("free_ok") and not a.get("free_blocked"):
                line = f"{name}: paid lane PAUSED - {a['reason']}"
                back = _back(a.get("back_at"))
                if back:
                    line += f", back at {back}"
                models = a.get("free_models") or []
                line += ("; free SWE-2 lane open"
                         + (f" ({', '.join(str(m) for m in models)})" if models else ""))
            else:
                line = f"{name}: PAUSED - {a['reason']}"
                back = _back(a.get("back_at"))
                if back:
                    line += f", back at {back}"
                line += _free_held(a)
            lines.append(line)
        elif a["agent"] == "claude":
            if a.get("used_pct") is None:
                line = f"{name}: {a['reason']}"
            else:
                line = f"{name}: ~{a['used_pct']:.0f}% of this window used (est.)"
            if a.get("window_end"):
                line += f", window ends {_hhmm(a['window_end'])}"
            lines.append(line)
        elif a["agent"] == "devin":
            line = (f"{name}: {a['runs_today']} runs / "
                    f"{a['minutes_today']:.0f} min dispatched today")
            cap = (a.get("ceilings") or {}).get("max_runs_per_day")
            if cap is not None:
                line += f" (limit {cap:g} runs)"
                if a.get("calibrated"):
                    line += " (calibrated)"
            if a.get("running"):
                line += f", {a['running']} running"
            sess = a.get("sessions") or {}
            if sess.get("available"):
                ik = (sess.get("by_kind") or {}).get("interactive") or {}
                line += (f" · interactive {ik.get('sessions', 0)} sessions / "
                         f"{ik.get('minutes', 0.0):.0f} min, "
                         f"{_fmt_units(ik.get('input_tokens', 0))} in / "
                         f"{_fmt_units(ik.get('output_tokens', 0))} out")
                models = sess.get("by_model") or {}
                if models:
                    top = max(models, key=lambda m: sum(models[m].values()))
                    line += f" ({top})"
            if a.get("credits_today") is not None:
                line += (f" · credits {a['credits_today']:g} today / "
                         f"{a.get('credits_week'):g} wk")
            qd, qw = a.get("quota_daily_pct"), a.get("quota_weekly_pct")
            if qd is not None or qw is not None:
                line += " · quota " + " / ".join(
                    f"{q:g}% {label}" for q, label in
                    ((qd, "d"), (qw, "w")) if q is not None)
            line += _free_held(a)
            lines.append(line)
        elif a["agent"] == "tobor":
            pools = a.get("pools") or []
            if not pools:
                line = f"{name}: {a['reason']}"
            else:
                line = f"{name}: " + ", ".join(
                    f"{p['provider']} {p['used']}/{p['limit']} {p['pool']}"
                    for p in pools) + " today"
                resets = [p["resets_at"] for p in pools if p.get("resets_at")]
                if resets:
                    line += f"; resets {_hhmm(min(resets))}"
            lines.append(line)
        else:
            lines.append(f"{name}: {a.get('reason', '')}")
        if a["agent"] == "claude":
            fams = a.get("families_paused") or {}
            if fams and lines:
                parts = []
                for fam, back in sorted(fams.items()):
                    dt = _parse_dt(back)
                    parts.append(f"{fam} paused until {dt.strftime('%m-%d %H:%M')}"
                                 if dt else f"{fam} paused")
                lines[-1] += " · " + " · ".join(parts)
            lines.extend(a.get("ledger_lines") or [])
    return "\n".join(lines)
