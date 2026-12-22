"""`agentflow health` rendering: one screen of text, or stable JSON.

render(doc) is <= 40 lines, ASCII-safe, fixed section order, `needs you` LAST -
the bottom line the eye lands on. render_json(doc) dumps a stable projection:
sorted keys, no `evidence` strings (they carry ages that tick every run), so
two runs over an unchanged install are byte-identical. Free text from the doc
(evidence, whys, titles) is scrubbed again here - a doc built elsewhere is
still safe to print.
"""
import json

from agentflow_loop.health import _clean

_ORDER = ("installs", "overseers", "budget", "queue", "runs", "hardware",
          "needs_you")
_LABEL = {"needs_you": "needs you"}
_NUM = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)


def _body(key, sec) -> str:
    if key == "installs":
        return " | ".join(
            f"{i.get('name', '?')} {i.get('state', '?')}"
            + (f" ({_clean(i['evidence'])})" if i.get("evidence") else "")
            for i in sec.get("items") or []) or "no installs"
    if key == "overseers":
        ev = _clean(sec.get("evidence") or "")
        return f"{sec.get('state', '?')} - {ev}" if ev else str(sec.get("state") or "?")
    if key == "budget":
        if sec.get("state") == "skipped":
            return "skipped (--quick)"
        devin, cw = sec.get("devin"), sec.get("claude_window")
        left = (f"devin {devin:.0f}%" if _NUM(devin)
                else f"devin unknown ({_clean(sec.get('why') or 'no numeric reader')})")
        right = (f"claude plan-window {cw:.0f}%" if _NUM(cw)
                 else "claude plan-window unknown "
                      f"({_clean(sec.get('claude_why') or 'no numeric reader')})")
        return f"{left} | {right}"
    if key == "queue":
        counts = sec.get("counts") or {}
        parts = [f"{counts[s]} {s}" + (" waiting" if s == "Approved" else "")
                 for s in ("Review", "Approved", "Queued", "In progress", "Blocked")
                 if counts.get(s)]
        parts += [f"pile {p.get('repo')} {p.get('pile')}/{p.get('cap')}"
                  for p in sec.get("piles") or []]
        return ", ".join(parts) or "none"
    if key == "runs":
        tail = ", ".join(f"{c.get('cause')} x{c.get('n')}"
                         for c in sec.get("causes") or [])
        text = f"{sec.get('alive', 0)} alive, {sec.get('dead_24h', 0)} dead in 24h"
        return f"{text} ({tail})" if tail else text
    if key == "hardware":
        return " | ".join(str(x) for x in sec.get("lines") or []) or "ok"
    items = sec.get("items") or []  # needs_you
    if not items:
        return "nothing"
    head = "; ".join(f"{i.get('n')}. {i.get('repo')}: {_clean(i.get('title'))[:40]}"
                     for i in items[:3])
    if len(items) > 3:
        head += f"; and {len(items) - 3} more"
    return f"{len(items)}  -> {head}   (agentflow decisions)"


def render(doc) -> str:
    """`label:` body per section, fixed order, `needs you:` always last."""
    doc = doc if isinstance(doc, dict) else {}
    lines = []
    for key in _ORDER:
        sec = doc.get(key)
        if not isinstance(sec, dict):
            continue
        body = (f"unknown ({_clean(sec.get('why') or 'no detail')})"
                if sec.get("state") == "unknown" and set(sec) <= {"state", "why"}
                else _body(key, sec))
        lines.append(f"{(_LABEL.get(key, key) + ':'):<11} {body}")
    return "\n".join(lines)


def _stable(value):
    if isinstance(value, dict):
        return {k: _stable(v) for k, v in value.items() if k != "evidence"}
    if isinstance(value, list):
        return [_stable(v) for v in value]
    return _clean(value) if isinstance(value, str) else value


def render_json(doc) -> str:
    return json.dumps(_stable(doc if isinstance(doc, dict) else {}),
                      indent=1, sort_keys=True, default=str)
