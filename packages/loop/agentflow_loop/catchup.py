"""The per-surface "since you looked" marker and the grouped catchup summary.
mark_seen is the only marker writer (the `seen` verb and the news hook)."""

from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

from agentflow_loop import events

SURFACES = ("cli", "phone")
_ORDER = ("escalated", "run-died", "verified-red", "decided", "merged",
          "verified-green", "done")
_hhmm = lambda ts: str(ts)[11:16] if "T" in str(ts) else str(ts)[:16]


def _load(state_dir) -> dict:
    try:
        data = json.loads((Path(state_dir) / "catchup-seen.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _ago(since, now) -> str:
    try:
        delta = datetime.fromisoformat(str(now)) - datetime.fromisoformat(str(since))
        m = max(int(delta.total_seconds()) // 60, 0)
    except ValueError:
        return "?"
    return (f"{m // 1440}d ago" if m >= 1440 else
            f"{m // 60}h ago" if m >= 60 else f"{m}m ago")


def last_seen(state_dir, surface, now=None):
    if surface not in SURFACES:
        raise ValueError(f"unknown surface {surface!r}")
    stored = _load(state_dir).get(surface)
    if isinstance(stored, str) and stored:
        return stored
    now = now or datetime.now().astimezone()
    return (now - timedelta(hours=24)).isoformat(timespec="seconds")


def mark_seen(state_dir, surface, now=None):
    if surface not in SURFACES:
        raise ValueError(f"unknown surface {surface!r}")
    stamp = (now or datetime.now().astimezone()).isoformat(timespec="seconds")
    data = _load(state_dir)
    data[surface] = stamp
    path = Path(state_dir) / "catchup-seen.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    tmp.replace(path)
    return stamp


def summary(state_dir, surface, now=None, top=5, max_lines=12) -> dict:
    now = now or datetime.now().astimezone()
    last = last_seen(state_dir, surface, now)
    groups, decided = {kind: [] for kind in _ORDER}, set()
    for rec in reversed(events.since(state_dir, last)):
        kind = rec.get("kind")
        if kind == "decided":
            decided.add(rec.get("ref"))
        if kind in groups and (kind != "escalated" or rec.get("ref") not in decided):
            groups[kind].append(rec)
    for rows in groups.values():
        rows.reverse()
    return {"surface": surface, "since": last, "top": top, "max_lines": max_lines,
            "now": now.isoformat(timespec="seconds") if hasattr(now, "isoformat") else str(now),
            "groups": groups, "total": sum(len(v) for v in groups.values())}


def _part(kind, rows) -> str:
    n = len(rows)
    if kind == "run-died":
        text = ", ".join(f"{c} x{v}" for c, v in Counter(
            str(r.get("cause") or "?") for r in rows).most_common())
        return f"{n} run{'s' if n != 1 else ''} died ({text})"
    if kind == "escalated":
        return f"{n} escalation{'s' if n != 1 else ''} waiting on you"
    return f"{n} " + {"verified-red": "verified red", "merged": "merged",
                      "verified-green": "verified green"}.get(kind, kind)


def _line(rec) -> str:
    return "  " + " ".join(p for p in (
        _hhmm(rec.get("ts", "")), str(rec.get("repo", "")),
        str(rec.get("ref", "")), str(rec.get("text", ""))) if p)


def render(s: dict) -> str:
    if not s["total"]:
        return f"nothing since {_hhmm(s['since'])}"
    parts = ", ".join(_part(k, s["groups"][k]) for k in _ORDER if s["groups"][k])
    headline = f"since {_hhmm(s['since'])} ({_ago(s['since'], s['now'])}): {parts}"
    body, budget, left = [], s["max_lines"], []
    for kind in _ORDER:
        rows = s["groups"][kind]
        shown = min(s["top"], max(budget, 0), len(rows))
        body += [_line(r) for r in list(reversed(rows))[:shown]]
        more = len(rows) - shown
        if more and budget > shown:
            body.append(f"  +{more} more (agentflow catchup --kind {kind})")
            shown, more = shown + 1, 0
        budget -= shown
        if more:
            left.append(more)
    if left:
        body.append(f"  +{sum(left)} more events in {len(left)} groups")
    return "\n".join([headline, *body])


def drilldown(state_dir, surface, kind, limit=50, now=None) -> str:
    last = last_seen(state_dir, surface, now)
    rows = [r for r in reversed(events.since(state_dir, last)) if r.get("kind") == kind]
    if not rows:
        return f"nothing since {_hhmm(last)}"
    lines = [_line(r) for r in rows[:limit]]
    if len(rows) > limit:
        lines.append(f"  +{len(rows) - limit} more")
    return "\n".join(lines)


def heartbeat(state_dir, now=None) -> str:
    now = now or datetime.now().astimezone()
    last = last_seen(state_dir, "cli", now)
    new = len(events.since(state_dir, last))
    stamp = now.strftime("%H:%M") if hasattr(now, "strftime") else _hhmm(now)
    try:
        pile = json.loads((Path(state_dir) / "beat-digest.json").read_text(encoding="utf-8"))["review_rows"]
        pile = len(pile) if isinstance(pile, (list, dict)) else int(pile)
    except (OSError, ValueError, KeyError, TypeError):
        pile = "?"
    tail = "nothing changed" if not new else f"{new} new since {_hhmm(last)}"
    return f"alive {stamp}, {tail}, pile {pile}"
