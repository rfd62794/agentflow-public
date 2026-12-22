"""The status page: STATUS.md and dashboard.html.

Ported from Portfolio/pulse.py (render_md, render_html, CSS). Additions for the board: the
untriaged tier, a Focus block, numbered proposals in "Waiting on you", and read-only sections
for summaries other installs publish (the Tower's "Work" board on the laptop).
"""

from __future__ import annotations

import html
from dataclasses import dataclass, field

TIER_ORDER = ["active", "untriaged", "infra", "parked", "external", "done", "archived"]
TIER_LABEL = {
    "active": "Active",
    "untriaged": "Untriaged (found by the agents)",
    "infra": "Infrastructure",
    "parked": "Parked",
    "external": "External",
    "done": "Done",
    "archived": "Archived",
}

QUEUE_GROUPS = [("Queued", "Awaiting your approval"), ("Approved", "Awaiting dispatch"),
                ("In progress", "In progress"), ("Review", "In review (branch ready)"), ("Blocked", "Blocked")]


@dataclass
class Extras:
    """What the board adds on top of pulse.py's page."""
    title: str = "Portfolio status"
    focus: str | None = None
    focus_next: str = ""
    focus_waiting: list = field(default_factory=list)
    focus_queue: list = field(default_factory=list)      # queue rows (dicts) in the focus repos
    proposals: list = field(default_factory=list)        # [("P3", "park OperatorGame? idle 45 days")]
    remotes: list = field(default_factory=list)          # [{"label", "summary": dict|None, "error": str}]


def _focus_md(x: Extras) -> list[str]:
    if not x.focus:
        return []
    lines = [f"## Focus: {x.focus}", ""]
    if x.focus_next:
        lines.append(f"**Next:** {x.focus_next}")
    lines += [f"- [ ] {w}" for w in x.focus_waiting]
    lines += [f"- {q['status']}: {q['repo']} / {q['file']}" for q in x.focus_queue]
    return lines + [""]


def _remotes_md(x: Extras) -> list[str]:
    lines = []
    for r in x.remotes:
        s = r.get("summary")
        if not s:
            lines += ["", f"## {r['label']} (read-only)", "", f"_Not available: {r.get('error') or 'no summary'}_"]
            continue
        focus = f" · focus: {s['focus']}" if s.get("focus") else ""
        lines += ["", f"## {r['label']} (read-only, {s.get('install', '?')}, generated {s.get('generated_at', '?')}){focus}", "",
                  "| Project | Tier | Waiting | Next | Flags |", "|---|---|---|---|---|"]
        for p in s.get("projects", []):
            flags = "; ".join(t for _, t in p.get("flags", [])) or "-"
            lines.append(f"| {p['name']} | {p['tier']} | {p.get('waiting_count', 0)} | {p.get('next', '')} | {flags} |")
    return lines


def render_md(cfg, projects, extra, when, queue, extras: Extras | None = None) -> str:
    x = extras or Extras()
    lines = [f"# {x.title}", "", f"_Generated {when:%Y-%m-%d %H:%M} by agentflow board - edit the board file, not this one._", ""]
    lines += _focus_md(x)
    lines += ["## Needs attention", ""]
    for sev, text in extra:
        lines.append(f"- **{sev}** {text}")
    for p in projects:
        for sev, text in p.flags:
            if sev != "info":
                lines.append(f"- **{sev}** {p.name}: {text}")
    lines += ["", "## Waiting on you", ""]
    for p in projects:
        for w in p.waiting:
            lines.append(f"- [ ] {p.name}: {w}")
    for w in cfg.get("housekeeping", []):
        lines.append(f"- [ ] Housekeeping: {w}")
    for label, text in x.proposals:
        lines.append(f"- [ ] {label}: {text} (reply `yes {label}` or `no {label}`)")
    if queue:
        lines += ["", "## Queue", ""]
        for status, label in QUEUE_GROUPS:
            items = queue.get(status, [])
            lines.append(f"**{label}** ({len(items)})")
            for q in items:
                branch = f" · `{q['branch']}`" if q["branch"] else ""
                held = (f" · waiting on {', '.join(q['depends_on'])}"
                        if status == "Approved" and q.get("depends_on") else "")
                lines.append(f"- {q['repo']} / {q['file']} · {q['assigned']}{branch}{held}")
            lines.append("")
    for tier in TIER_ORDER:
        group = [p for p in projects if p.tier == tier]
        if not group:
            continue
        lines += ["", f"## {TIER_LABEL[tier]} ({len(group)})", "", "| Project | Last commit | Health | Next |", "|---|---|---|---|"]
        for p in group:
            h = p.health
            age = f"{h.days}d" if h and h.days is not None else "-"
            health = "; ".join(t for _, t in p.flags) or ("clean" if h and h.exists else "remote only")
            lines.append(f"| {p.name} | {age} | {health} | {p.next} |")
            for c in getattr(p, "children", ()) or ():
                detail = c.get("next") or "-"
                if c.get("questions"):
                    detail += f" ({c['questions']} open question{'s' * (c['questions'] != 1)})"
                lines.append(f"| ↳ {c.get('id')}: {c.get('label') or c.get('id')} | | | {detail} |")
    lines += _remotes_md(x)
    return "\n".join(lines) + "\n"


CSS = """
:root{--bg:#F3F5F8;--surface:#FFFFFF;--ink:#172033;--muted:#5B6577;--line:#DCE1EA;--accent:#2F5BD3;
--ok:#1F8A5B;--ok-bg:#E3F3EA;--warn:#9A6212;--warn-bg:#FBF0DC;--crit:#B63A26;--crit-bg:#FBE6E1;--info:#4A5568;--info-bg:#EBEEF3}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){--bg:#0F141C;--surface:#161D28;--ink:#E4E9F2;--muted:#95A0B3;
--line:#263041;--accent:#7C9CF5;--ok:#5CCB93;--ok-bg:#15301F;--warn:#E7B45A;--warn-bg:#35280F;--crit:#F08A74;--crit-bg:#3A1B15;--info:#AEB8C8;--info-bg:#1E2633}}
:root[data-theme="dark"]{--bg:#0F141C;--surface:#161D28;--ink:#E4E9F2;--muted:#95A0B3;--line:#263041;--accent:#7C9CF5;
--ok:#5CCB93;--ok-bg:#15301F;--warn:#E7B45A;--warn-bg:#35280F;--crit:#F08A74;--crit-bg:#3A1B15;--info:#AEB8C8;--info-bg:#1E2633}
body{background:var(--bg);color:var(--ink);font:15px/1.5 "IBM Plex Sans",system-ui,sans-serif}
.wrap{max-width:1080px;margin:0 auto;padding-inline:16px;padding-block:28px 56px;display:grid;gap:28px}
h1,h2{font-family:"Bricolage Grotesque","IBM Plex Sans",system-ui,sans-serif;text-wrap:balance;margin:0}
h1{font-size:30px;letter-spacing:-.01em}h2{font-size:19px;display:flex;align-items:baseline;gap:10px}
.sub{color:var(--muted);margin:4px 0 0}
.mono,td.age{font-family:"IBM Plex Mono",ui-monospace,monospace;font-variant-numeric:tabular-nums}
.tally{display:flex;flex-wrap:wrap;gap:8px}
.tally a{display:flex;gap:8px;align-items:baseline;padding:6px 12px;border:1px solid var(--line);border-radius:999px;background:var(--surface);color:var(--ink);text-decoration:none}
.tally a:hover,.tally a:focus-visible{border-color:var(--accent);outline:none}
.tally b{font-family:"IBM Plex Mono",monospace}
.tally .over{border-color:var(--warn);color:var(--warn)}
.cols{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,420px),1fr));gap:16px}
.panel{background:var(--surface);border:1px solid var(--line);border-radius:10px;padding:16px 18px;display:grid;gap:10px;align-content:start}
.panel h2{font-size:16px}
ul.list{list-style:none;margin:0;padding:0;display:grid;gap:8px}
ul.list li{display:grid;grid-template-columns:auto 1fr;gap:10px;align-items:start}
.who{font-weight:600}
.pill{display:inline-block;font:600 11px/1 "IBM Plex Mono",monospace;letter-spacing:.04em;text-transform:uppercase;padding:4px 7px;border-radius:5px;white-space:nowrap}
.crit{color:var(--crit);background:var(--crit-bg)}.warn{color:var(--warn);background:var(--warn-bg)}
.ok{color:var(--ok);background:var(--ok-bg)}.info{color:var(--info);background:var(--info-bg)}
.box{width:14px;height:14px;margin-top:4px;border:1.5px solid var(--muted);border-radius:3px}
.count{font:500 13px "IBM Plex Mono",monospace;color:var(--muted)}
.table{overflow-x:auto;background:var(--surface);border:1px solid var(--line);border-radius:10px}
table{width:100%;border-collapse:collapse;min-width:640px}
th{font:600 11px "IBM Plex Mono",monospace;letter-spacing:.06em;text-transform:uppercase;color:var(--muted);text-align:left;padding:10px 14px;border-bottom:1px solid var(--line)}
td{padding:10px 14px;border-bottom:1px solid var(--line);vertical-align:top}
tr:last-child td{border-bottom:0}
td.name{font-weight:600;white-space:nowrap}td.name small{display:block;font-weight:400;color:var(--muted);white-space:normal;max-width:28ch}
td.age{color:var(--muted);white-space:nowrap}
td.health{display:flex;flex-wrap:wrap;gap:5px}
.empty{color:var(--muted)}
section{display:grid;gap:10px}
"""


def pill(sev: str, text: str) -> str:
    return f'<span class="pill {sev}">{html.escape(text)}</span>'


def render_html(cfg, projects, extra, when, queue, extras: Extras | None = None) -> str:
    x = extras or Extras()
    e = html.escape
    by_tier = {t: [p for p in projects if p.tier == t] for t in TIER_ORDER}
    wip = cfg.get("wip_limit", 4)

    tally = []
    for t in TIER_ORDER:
        n = len(by_tier[t])
        cls = ' class="over"' if t == "active" and n > wip else ""
        tally.append(f'<a href="#{t}"{cls}>{TIER_LABEL[t]} <b>{n}</b></a>')

    attention = [(sev, "Portfolio", text) for sev, text in extra]
    attention += [(sev, p.name, text) for p in projects for sev, text in p.flags if sev != "info"]
    attention.sort(key=lambda x: {"crit": 0, "warn": 1}.get(x[0], 2))
    att_html = "".join(f"<li>{pill(s, s)}<span><span class=who>{e(n)}</span> - {e(t)}</span></li>" for s, n, t in attention) \
        or '<li><span class="pill ok">ok</span><span>Nothing flagged. Every active and infra repo is committed and pushed.</span></li>'

    waiting = [(p.name, w) for p in projects for w in p.waiting] + [("Housekeeping", w) for w in cfg.get("housekeeping", [])]
    waiting += [(label, f"{text} (reply yes {label} / no {label})") for label, text in x.proposals]

    focus_html = ""
    if x.focus:
        items = [f"<li><span class=\"box\" aria-hidden=\"true\"></span><span>{e(w)}</span></li>" for w in x.focus_waiting]
        items += [f"<li>{pill('info', q['status'])}<span>{e(q['repo'])} / {e(q['file'])}</span></li>" for q in x.focus_queue]
        nxt = f"<p><b>Next:</b> {e(x.focus_next)}</p>" if x.focus_next else ""
        focus_html = (f'<div class="panel"><h2>Focus: {e(x.focus)}</h2>{nxt}'
                      f'<ul class="list">{"".join(items)}</ul></div>')

    remote_html = []
    for r in x.remotes:
        s = r.get("summary")
        if not s:
            remote_html.append(f'<section><h2>{e(r["label"])} <span class="count">read-only</span></h2>'
                               f'<p class="empty">Not available: {e(r.get("error") or "no summary")}</p></section>')
            continue
        rows = "".join(
            f'<tr><td class="name">{e(p["name"])}</td><td>{e(p["tier"])}</td><td class="age">{int(p.get("waiting_count", 0))}</td>'
            f'<td><div class="health">{"".join(pill(sv, t) for sv, t in p.get("flags", [])) or pill("ok", "clean")}</div></td>'
            f'<td>{e(p.get("next", ""))}</td></tr>' for p in s.get("projects", []))
        remote_html.append(
            f'<section><h2>{e(r["label"])} <span class="count">read-only · {e(str(s.get("install", "?")))} · {e(str(s.get("generated_at", "?")))}</span></h2>'
            f'<div class="table"><table><thead><tr><th>Project</th><th>Tier</th><th>Waiting</th><th>Health</th><th>Next</th></tr></thead>'
            f'<tbody>{rows}</tbody></table></div></section>')
    wait_html = "".join(f'<li><span class="box" aria-hidden="true"></span><span><span class=who>{e(n)}</span> - {e(w)}</span></li>' for n, w in waiting)

    queue_rows = []
    for status, _label in QUEUE_GROUPS:
        for q in queue.get(status, []):
            branch = f' <span class="mono">{e(q["branch"])}</span>' if q["branch"] else ""
            held = (f' · <span class="sub">waiting on {e(", ".join(q["depends_on"]))}</span>'
                    if status == "Approved" and q.get("depends_on") else "")
            queue_rows.append(f'<li>{pill("info", status)}<span><span class=who>{e(q["repo"])}</span> - {e(q["title"])} · {e(q["assigned"])}{branch}{held}</span></li>')
    queue_html = "".join(queue_rows) or '<li><span class="pill ok">empty</span><span>Nothing on the queue.</span></li>'

    sections = []
    for t in TIER_ORDER:
        group = by_tier[t]
        if not group:
            continue
        rows = []
        for p in group:
            h = p.health
            age = f"{h.days}d ago" if h and h.days is not None else "-"
            chips = "".join(pill(s, txt) for s, txt in p.flags) or (pill("ok", "clean") if h and h.exists else pill("info", "remote only"))
            what = f"<small>{e(p.what)}</small>" if p.what else ""
            nxt = e(p.next) if p.next else '<span class="empty">-</span>'
            rows.append(f'<tr><td class="name">{e(p.name)}{what}</td><td class="age">{age}</td><td><div class="health">{chips}</div></td><td>{nxt}</td></tr>')
            for c in getattr(p, "children", ()) or ():
                detail = e(c.get("next") or "-")
                if c.get("questions"):
                    detail += (f' <span class="sub">({int(c["questions"])} open '
                               f'question{"s" * (c["questions"] != 1)})</span>')
                rows.append(
                    f'<tr><td class="name"><small>↳ {e(str(c.get("id") or ""))} · '
                    f'{e(str(c.get("label") or c.get("id") or ""))}</small></td>'
                    f'<td class="age"></td><td></td><td>{detail}</td></tr>')
        sections.append(
            f'<section id="{t}"><h2>{TIER_LABEL[t]} <span class="count">{len(group)}</span></h2>'
            f'<div class="table"><table><thead><tr><th>Project</th><th>Last commit</th><th>Health</th><th>Next action</th></tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table></div></section>'
        )

    return f"""<title>{e(x.title)}</title>
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Bricolage+Grotesque:opsz,wght@12..96,600;12..96,700&family=IBM+Plex+Mono:wght@400;500;600&family=IBM+Plex+Sans:wght@400;600&display=swap">
<style>{CSS}</style>
<div class="wrap">
<header><h1>{e(x.title)}</h1><p class="sub">Generated <span class="mono">{when:%Y-%m-%d %H:%M}</span> by agentflow board. Work-in-progress limit: {wip} active.</p></header>
{focus_html}
<nav class="tally" aria-label="Tiers">{"".join(tally)}</nav>
<div class="cols">
<div class="panel"><h2>Needs attention <span class="count">{len(attention)}</span></h2><ul class="list">{att_html}</ul></div>
<div class="panel"><h2>Waiting on you <span class="count">{len(waiting)}</span></h2><ul class="list">{wait_html}</ul></div>
<div class="panel"><h2>Queue <span class="count">{len(queue_rows)}</span></h2><ul class="list">{queue_html}</ul></div>
</div>
{"".join(sections)}
{"".join(remote_html)}
</div>
"""
