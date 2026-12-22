"""`agentflow health`: is everything up, and what needs me - as data.

collect() composes the sibling verbs' readers behind a seams namespace; each
section runs inside its own try/except - unreadable is {"state": "unknown",
"why": "<ExcType>: <msg>"} (paths elided, whitespace collapsed, <=120 chars),
never ok, never zero; budget reads the saved picture only. Read-only: the
sweep runs audit=False and decisions.number write=False, so collect leaves the
state dir untouched; evidence, whys and decision titles are scrubbed through
_clean (scrub.scrub_text + scrub.scrub_home_paths) before they reach the doc.
exit_code: 0 quiet; 1 needs-you/down/stale or any unknown section.
"""
import re
from datetime import datetime, timedelta
from types import SimpleNamespace

from agentflow_loop import cloud_watch, ledgers, overseer_status, peers, scrub, \
    spend

# A reader exception's msg can carry a local path; the why ships in the doc.
_PATH_RE = re.compile(r"(?<![A-Za-z])[A-Za-z]:[\\/][^\s'\")\]]*|(?<![\w\\])\\\\"
                      r"[^\s'\")\]]+|(?<![\w\\])\w+\\[\w\\.-]+|(?<![\w:/])/[^\s'\")\]]+")


def default_seams(settings) -> SimpleNamespace:
    from agentflow_loop import collective, dead_agents, devin_meter, \
        hardware_alerts, tick
    o = overseer_status.default_seams(settings)
    # collective.build's own budget readers refresh-and-write; health stubs them.
    ro = SimpleNamespace(budget_lines=lambda s: [], spend_current=lambda s: {})
    return SimpleNamespace(
        now=datetime.now, build=lambda: collective.build(settings, seams=ro),
        queue_doc=lambda: collective.build(settings, seams=ro),
        hardware_lines=lambda: hardware_alerts.hardware_lines(settings),
        peers_state=lambda: peers._load(settings.state_dir),
        cloud_peer=lambda: cloud_watch.cloud_peer(settings),
        tailscale_status=cloud_watch._tailscale_status,
        children_line=lambda: overseer_status._children_line(settings, o),
        beat_line=lambda: overseer_status._beat_line(o), live_children=lambda: _live_children(settings, o),
        review_piles=lambda: overseer_status._review_piles(o),
        quota=lambda: devin_meter.quota(getattr(settings, "budget", None) or {}),
        spend_picture=lambda: spend.cached(settings), sweep=dead_agents.sweep,
        death_events=lambda: ledgers.read(settings.state_dir, "dispatch_logs/death_events"),
        decisions=lambda: tick.numbered_decisions(settings, write=False))

def _clean(text) -> str:
    """One egress scrub for the doc's free text: secrets through scrub_text,
    then the home-dir username through scrub_home_paths. Idempotent."""
    return scrub.scrub_home_paths(scrub.scrub_text(str(text)))

_why = lambda text, limit=120: _clean(
    _PATH_RE.sub("[path]", " ".join(str(text or "").split())))[:limit]

def _live_children(settings, o) -> list:
    return [(f"{repo}/{file}", rec, overseer_status._log_age_s(rec))
            for (repo, file), rec in sorted((o.last_runs() or {}).items())
            if repo not in getattr(settings, "protected", ())
            and isinstance(rec, dict) and o.record_alive(rec)]

def _peer(name, entry, now, stale_s) -> dict:
    pdoc = entry.get("doc") if isinstance(entry, dict) else None
    age = peers._age_s(pdoc.get("updated_at"), now) if isinstance(pdoc, dict) else None
    if age is not None:
        return {"name": name, "state": "up" if age <= stale_s else "down",
                "evidence": f"status {int(age // 60)}m old"}
    why = _why(entry.get("error")) if isinstance(entry, dict) else ""
    return {"name": name, "state": "unknown", "evidence": why or "no heartbeat data"}

def _installs(settings, seams, now, quick) -> dict:
    doc, conf = seams.build(), getattr(settings, "collective", None) or {}
    label = str(doc.get("label") or doc.get("install") or "here")
    items = [{"name": label, "state": "up", "evidence": "this install"}]
    cloud = seams.cloud_peer()
    cname = str(cloud.get("install") or cloud_watch.CLOUD) if isinstance(cloud, dict) else ""
    stale_s = float(conf.get("stale_minutes")
                    or peers.DEFAULT_STALE_MINUTES) * 60
    cache = (seams.peers_state() or {}).get("entries") or []
    skip = (label.lower(), str(doc.get("install") or "").lower(), cname.lower())
    for spec in conf.get("peers") or []:
        name = str(spec.get("install") or spec.get("repo") or "") if isinstance(spec, dict) else ""
        if name and name.lower() not in skip:
            entry = next((e for e in cache if isinstance(e, dict)
                          and str(e.get("install")) == name), None)
            items.append(_peer(name, entry, now, stale_s))
    if isinstance(cloud, dict):
        ts = seams.tailscale_status()
        on = cloud_watch.peer_online(ts, cloud) if isinstance(ts, dict) else None
        items.append({"name": cname,
                      "state": {True: "up", False: "down"}.get(on, "unknown"),
                      "evidence": {True: "on the tailnet", False: "not on tailnet"}
                      .get(on, "tailscale status unavailable")})
    for item in items:
        item["evidence"] = _clean(item.get("evidence") or "")
    states = {i["state"] for i in items}
    return {"state": "down" if "down" in states else "unknown"
            if "unknown" in states else "up", "items": items}

def _overseers(settings, seams, now, quick) -> dict:
    children, beat = seams.children_line(), seams.beat_line()
    live = seams.live_children()
    stalled = any(a is not None and a >= overseer_status.STALL_S
                  for _k, _r, a in live)
    return {"state": "down" if not live and str(beat).strip() == "beat: no record"
            else "stale" if stalled else "up", "live": len(live),
            "stalled": bool(stalled), "evidence": _clean(f"{children}; {beat}")}

def _budget(settings, seams, now, quick) -> dict:
    if quick:
        return {"state": "skipped", "evidence": "skipped (--quick)"}
    num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)
    q = seams.quota()
    pct = next((float(q[k]) for k in ("weekly_pct", "daily_pct")
                if num(q.get(k))), None) if isinstance(q, dict) else None
    pic = seams.spend_picture()     # the saved picture only - never a refresh
    cw = ((spend.verdict(pic or {}, "claude").get("ledgers")
           or {}).get("seven_day") or {}).get("pct")
    out = {"state": "ok" if pct is not None else "unknown", "devin": pct,
           "claude_window": float(cw) if num(cw) else None}
    if pct is None:
        out["why"] = _why(q.get("error")) if isinstance(q, dict) and q.get("error") \
            else "no numeric percent in the devin quota read"
    if not num(cw):
        out["claude_why"] = ("no claude seven-day pct in the saved picture"
                             if isinstance(pic, dict)
                             else "saved picture missing or stale")
    return out

def _queue(settings, seams, now, quick) -> dict:
    doc = seams.queue_doc()
    if not isinstance(doc, dict) or "queue" not in doc:
        return {"state": "unknown",
                "why": "queue_doc() carried no 'queue' section"}
    queue = doc["queue"]
    return {"state": "ok",
            "counts": {s: peers._queue_count(queue, s) for s in
                       ("Review", "Approved", "Queued", "In progress", "Blocked")},
            "piles": [{"repo": r, "pile": int(p), "cap": int(c)}
                      for r, p, c in (seams.review_piles() or [])]}

def _runs(settings, seams, now, quick) -> dict:
    causes = {}
    for rec in (seams.death_events() or ([], 0))[0]:
        ts = ledgers._record_ts(rec)
        ts = ts.astimezone().replace(tzinfo=None) if ts and ts.tzinfo else ts
        if ts is None or (now - ts) > timedelta(hours=24):
            continue
        c = str(rec.get("cause") or "unclassified")
        causes[c] = causes.get(c, 0) + 1
    report = seams.sweep(settings, apply=False, audit=False, source="health")
    if not isinstance(report, dict):
        return {"state": "unknown", "why": "sweep returned no report"}
    if report.get("errors"):
        return {"state": "unknown",
                "why": _why("; ".join(str(e) for e in report["errors"]))}
    sweep_dead = sum(len(report.get(k) or [])
                     for k in ("dead_in_progress", "ghosts", "orphans"))
    return {"state": "ok", "alive": len(seams.live_children()),
            "dead_24h": sum(causes.values()), "sweep_dead": sweep_dead,
            "causes": [{"cause": c, "n": n} for c, n in
                       sorted(causes.items(), key=lambda kv: (-kv[1], kv[0]))]}

def _hardware(settings, seams, now, quick) -> dict | None:
    """The hardware-alerts lines (held findings, an active rest or quiet
    window) as one section; a seams namespace that does not provide the
    reader skips the section entirely rather than marking it unknown."""
    fn = getattr(seams, "hardware_lines", None)
    if fn is None:
        return None
    lines = [str(x) for x in (fn() or [])]
    return {"state": "warn" if lines else "ok", "lines": lines}


def _needs_you(settings, seams, now, quick) -> dict:
    items = [{"n": d.n, "repo": d.repo, "title": _clean(d.title),
              "status": d.status,
              "waiting_on": [str(w) for w in (d.waiting_on or ())]}
             for d in sorted(seams.decisions() or [], key=lambda d: d.n)]
    return {"state": "ok", "items": items}


def collect(settings, seams=None, *, quick: bool = False) -> dict:
    """The health document: every section, fail-soft, in render order."""
    seams = seams or default_seams(settings)
    now = seams.now() or datetime.now()
    doc = {}
    for name, fn in (("installs", _installs), ("overseers", _overseers),
                     ("budget", _budget), ("queue", _queue), ("runs", _runs),
                     ("hardware", _hardware), ("needs_you", _needs_you)):
        try:
            sec = fn(settings, seams, now, quick)
        except Exception as exc:                                        # noqa: BLE001
            sec = {"state": "unknown", "why": _why(f"{type(exc).__name__}: {exc}")}
        if sec is not None:
            doc[name] = sec
    return doc


def exit_code(doc) -> int:
    doc = doc if isinstance(doc, dict) else {}
    secs = {k: (doc.get(k) or {}) for k in
            ("installs", "overseers", "budget", "queue", "runs", "needs_you")}
    i, o, n = secs["installs"], secs["overseers"], secs["needs_you"]
    return 1 if (i.get("state") in ("down", "stale")
                 or o.get("state") in ("down", "stale")
                 or n.get("items")
                 or any(s.get("state") == "unknown"
                        for s in secs.values())) else 0
