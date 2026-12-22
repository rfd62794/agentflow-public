"""The compact terminal summary (the default output)."""

from __future__ import annotations

from .model import Desk

_MARK = {"crit": "!!", "warn": "! ", "info": "  ", "ok": "  "}


def render(desk: Desk) -> str:
    s = desk.summary()
    prs = "n/a" if s["open_prs"] is None else s["open_prs"]
    lines = [f"Work desk {desk.generated_at}  network={'on' if desk.network else 'off'}",
             f"  repos {s['repos']} ({s['themes']} themes, {s['hands_off']} hands off) | "
             f"open PRs {prs} | Review rows {s['review_rows']} | Blocked rows {s['blocked_rows']} "
             f"| open decisions {s['decisions_open']}"]
    open_ = desk.decisions_by_status()["open"]
    if open_:
        lines.append("Needs you:")
        lines += [f"  [{d.urgency}] {d.id}: {d.title}" for d in open_]
    att = desk.attention()
    if att:
        lines.append("Attention:")
        for r in att:
            flags = "; ".join(f.text for f in r.flags if f.severity != "info")
            lines.append(f"{_MARK[r.risk]}{r.name} [{r.queue.code_line() if r.queue else 'hands off'}] {flags}")
    h = desk.harness
    pile = h.review_pile or {}
    tri = pile.get("triage")
    lines.append("Harness: review pile " + (
        ", ".join(f"{k} {v}" for k, v in tri.items()) if tri
        else f"{pile.get('rows', 0)} rows (unlabelled)")
        + (f" | live runs {h.live_runs.get('live', 0)}" if h.live_runs else "")
        + (f" | {h.autopilot}" if h.autopilot else ""))
    lines += [f"  {x}" for x in h.budget_lines[:6]]
    if desk.findings:
        lines.append(f"Findings ({len(desk.findings)}):")
        lines += [f"  {f.where}: {f.text}" for f in desk.findings[:12]]
    return "\n".join(lines)
