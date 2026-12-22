"""Server-rendered HTML pages for the local website.

Pure functions: every page takes the data dicts defined in
``docs/superpowers/plans/2026-09-21-web.md`` ("The data shapes") and returns an HTML string.
No I/O happens here. Every string coming from data is HTML-escaped before it reaches a page.
"""

from __future__ import annotations

import html
from datetime import datetime
from urllib.parse import quote

from agentflow_board.render import CSS as BOARD_CSS, pill

e = html.escape  # escapes <>&'" (quote=True is the default)

NAV = [("/", "Board"), ("/#focus", "Focus"), ("/#attention", "Attention"),
       ("/#waiting", "Waiting"), ("/#projects", "Projects"), ("/#queue", "Queue"),
       ("/#chat", "Chat"), ("/#sessions", "Sessions"), ("/#brief", "Brief"),
       ("/runs", "Runs"), ("/budget", "Budget"), ("/work", "Work"),
       ("/collective", "Collective")]

EXTRA_CSS = """
.topnav{display:flex;flex-wrap:wrap;gap:4px;align-items:center;padding:8px 16px;background:var(--surface);
border-bottom:1px solid var(--line);position:sticky;top:0;z-index:1}
.topnav a{padding:6px 12px;border-radius:8px;color:var(--ink);text-decoration:none;font-weight:600;font-size:14px}
.topnav a:hover{background:var(--info-bg)}
.topnav a[aria-current="page"]{background:var(--accent);color:#fff}
p.flash{margin:0;padding:10px 14px;border-radius:8px;background:var(--ok-bg);color:var(--ok);border:1px solid var(--ok)}
form{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
form.act{display:inline}
button,input,select{font:inherit;color:inherit}
input[type=text]{padding:7px 10px;border:1px solid var(--line);border-radius:8px;background:var(--surface);
min-width:16ch;flex:1}
select{padding:7px 10px;border:1px solid var(--line);border-radius:8px;background:var(--surface)}
button{padding:7px 12px;border:1px solid var(--line);border-radius:8px;background:var(--surface);
cursor:pointer;font-weight:600}
button:hover{border-color:var(--accent);color:var(--accent)}
pre{background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:12px;overflow-x:auto;
font:13px/1.5 "IBM Plex Mono",ui-monospace,monospace;white-space:pre-wrap;word-break:break-word}
.buttons{display:flex;flex-wrap:wrap;gap:6px;margin-top:6px}
.msg.you .who{color:var(--accent)}.msg.claude .who{color:var(--ok)}
input.who{flex:0 0 10ch;min-width:10ch}
td.name a.ext{color:var(--muted);font-size:12px;text-decoration:none}
td.name a.ext:hover{color:var(--accent)}
h3{font-size:14px;margin:10px 0 0;color:var(--muted);text-transform:uppercase;letter-spacing:.05em}
iframe.pane{width:100%;min-height:60vh;border:1px solid var(--line);border-radius:8px;background:var(--bg)}
.pane-open{display:flex;justify-content:center;padding:28px 0}
.pane-open a{padding:10px 22px;border:1px solid var(--line);border-radius:8px;background:var(--surface);
color:var(--ink);text-decoration:none;font-weight:600}
.pane-open a:hover{border-color:var(--accent);color:var(--accent)}
.chat-split{display:grid;grid-template-columns:1fr 1fr;gap:16px}
.chat-split iframe.pane{min-height:70vh}
iframe.pane.quick{min-height:40vh}
.dash{display:grid;gap:16px;grid-template-columns:repeat(auto-fit,minmax(340px,1fr))}
.dash>.wide{grid-column:1/-1}
@media (max-width:900px){.chat-split{grid-template-columns:1fr}}
@media (max-width:640px){.wrap{padding-inline:10px;gap:16px}}
"""


def _head(title: str, extra: str = "") -> str:
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{e(title)} - AgentFlow</title>
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Bricolage+Grotesque:opsz,wght@12..96,600;12..96,700&family=IBM+Plex+Mono:wght@400;500;600&family=IBM+Plex+Sans:wght@400;600&display=swap">
<style>{BOARD_CSS}{EXTRA_CSS}</style>
{extra}</head>
"""


def layout(title: str, body: str, active: str, flash: str = "") -> str:
    links = []
    for href, label in NAV:
        current = (' aria-current="page"'
                   if href == active or href == "/#" + active.lstrip("/") else "")
        links.append(f'<a href="{href}"{current}>{e(label)}</a>')
    flash_html = f'<p class="flash">{e(flash)}</p>' if flash else ""
    return _head(title) + f"""<body>
<nav class="topnav">{"".join(links)}</nav>
<main class="wrap">
{flash_html}
{body}
</main>
</body>
</html>"""


def frame(title: str, body: str, head_extra: str = "") -> str:
    """A page that lives inside one of the site's own iframes: same CSS, no top nav."""
    return _head(title, head_extra) + f"""<body>
<main class="wrap">
{body}
</main>
</body>
</html>"""


def action_button(text: str, token: str, label: str | None = None, back: str = "/") -> str:
    """A POST form that sends the chat command ``text`` through /act, labelled ``label or text``."""
    return (f'<form method="post" action="/act" class="act">'
            f'<input type="hidden" name="token" value="{e(token)}">'
            f'<input type="hidden" name="text" value="{e(text)}">'
            f'<input type="hidden" name="back" value="{e(back)}">'
            f'<button type="submit">{e(label or text)}</button></form>')


# The queue transitions a status offers, as chat commands. Queued waits on Robert's
# approval, Review on his merge check, Blocked on a requeue; the other statuses have
# no human edge, so they get no button.
_QUEUE_ACTIONS = {"Queued": "approve", "Review": "done", "Blocked": "requeue"}


def _queue_action_button(status: str, repo: str, file: str, token: str, back: str) -> str:
    verb = _QUEUE_ACTIONS.get(status)
    if not verb:
        return ""
    return action_button(f"{verb} {repo} {file}", token, label=verb.capitalize(), back=back)


def _panel_focus(d: dict, token: str) -> str:
    """The focus card from the home data: project, next step, its waiting list and
    queue items. Empty string when nothing is focused."""
    focus = d.get("focus")
    if not focus:
        return ""
    waiting = "".join(
        f'<li><span class="box" aria-hidden="true"></span><span>{e(w)}</span></li>'
        for w in focus.get("waiting", []))
    fqueue = "".join(
        f'<li>{pill("info", q["status"])}<span>'
        f'<a href="/directive/{quote(q["repo"], safe="")}/{quote(q["file"], safe="")}">'
        f'{e(q["repo"])} / {e(q["file"])}</a> {e(q.get("title", ""))}</span></li>'
        for q in focus.get("queue", []))
    nxt = f'<p><b>Next:</b> {e(focus["next"])}</p>' if focus.get("next") else ""
    return (f'<div class="panel" id="focus"><h2>Focus: {e(focus["name"])}</h2>{nxt}'
            f'<ul class="list">{waiting}{fqueue}</ul></div>')


def _panel_attention(attention: list) -> str:
    items = "".join(
        f'<li>{pill(a["sev"], a["sev"])}<span><span class=who>{e(a["who"])}</span> - {e(a["text"])}</span></li>'
        for a in attention)
    items = items or '<li><span class="pill ok">ok</span><span>Nothing flagged.</span></li>'
    return f'<div class="panel" id="attention"><h2>Needs attention</h2><ul class="list">{items}</ul></div>'


def _panel_waiting(waiting: list, token: str) -> str:
    """Proposals, decisions, roadmap drafts and PR items, with the action buttons and
    the review/PR links. Buttons come back to the panel's dashboard anchor."""
    items = []
    for w in waiting:
        label = f'<b>{e(w["label"])}</b> ' if w.get("label") else ""
        if w.get("kind") == "pr" and w.get("url"):
            review_link = (f' <a href="{e(w["url"])}" target="_blank" rel="noopener">'
                           f'open PR &#8599;</a>')
        elif w.get("kind") == "review":
            review_link = ' <a href="/queue">in review</a>'
        else:
            review_link = ""
        buttons = "".join(action_button(a, token, back="/#waiting") for a in w.get("actions", []))
        buttons = f'<span class="buttons">{buttons}</span>' if buttons else ""
        items.append(
            f'<li><span class="box" aria-hidden="true"></span>'
            f'<span>{label}{e(w["text"])}{review_link}{buttons}</span></li>')
    items_html = "".join(items) or '<li><span class="pill ok">ok</span><span>Nothing waiting.</span></li>'
    return f'<div class="panel" id="waiting"><h2>Waiting on you</h2><ul class="list">{items_html}</ul></div>'


def dashboard(d: dict, token: str, tier: str = "", q: str = "", flash: str = "") -> str:
    """The / page: one screen, every control surface as a panel in a grid. ``d`` is
    data.dashboard()'s aggregate - the page dicts keyed by name. ``tier``/``q`` filter
    the projects panel only."""
    home = d.get("home") or {}
    generated = home.get("generated_at") or "never"
    refresh = (f'<form method="post" action="/refresh" class="act">'
               f'<input type="hidden" name="token" value="{e(token)}">'
               f'<button type="submit">Refresh</button></form>')
    header = (f'<header><h1>AgentFlow</h1><p class="sub">Generated '
              f'<span class="mono">{e(generated)}</span> {refresh}</p></header>')
    grid = ('<div class="dash">'
            + _panel_focus(home, token)
            + _panel_attention(home.get("attention", []))
            + _panel_waiting(home.get("waiting", []), token)
            + _panel_projects(d.get("projects") or {}, tier, q)
            + _panel_queue(d.get("queue") or {}, token, back="/#queue")
            + _panel_chat(d.get("chat") or {}, token)
            + _panel_sessions(d.get("sessions") or [])
            + _panel_brief(d.get("brief") or {})
            + "</div>")
    return layout("Board", header + budget_strip(home.get("budget", [])) + grid, "/", flash)


def _panel_projects(d: dict, tier: str = "", q: str = "") -> str:
    """The projects panel: the tier/search filter plus one table per tier. The GET
    form targets /#projects, so filtering lands back on this dashboard panel."""
    needle = q.strip().lower()
    options = ['<option value="">All tiers</option>']
    for t in d.get("tiers", []):
        selected = " selected" if t["tier"] == tier else ""
        options.append(f'<option value="{e(t["tier"])}"{selected}>{e(t["label"])}</option>')
    form = (f'<form method="get" action="/#projects">'
            f'<select name="tier">{"".join(options)}</select>'
            f'<input type="text" name="q" value="{e(q)}" placeholder="name or what">'
            f'<button type="submit">Filter</button>'
            f'{"<a href=\"/#projects\">Clear</a>" if tier or q else ""}</form>')

    sections = []
    for t in d.get("tiers", []):
        if tier and t["tier"] != tier:
            continue
        rows = []
        for p in t.get("projects", []):
            if needle and needle not in p["name"].lower() and needle not in p.get("what", "").lower():
                continue
            if p.get("days") is not None:
                days = f'{p["days"]}d ago'
            else:
                days = "-" if p.get("local", True) else '<span class="sub">remote only</span>'
            flags = "".join(pill(sev, txt) for sev, txt in p.get("flags", [])) or pill("ok", "clean")
            gh = (f' <a class="ext" href="https://github.com/{quote(p["repo"], safe="/")}" '
                  f'target="_blank" rel="noopener">&#8599;</a>') if p.get("repo") else ""
            waiting = (pill("warn", f'{p["waiting_count"]} waiting')
                       if p.get("waiting_count") else "0")
            rows.append(
                f'<tr><td class="name"><a href="/project/{quote(p["name"], safe="")}">{e(p["name"])}</a>{gh}'
                f'<small>{e(p.get("what", ""))}</small></td><td class="age">{days}</td>'
                f'<td><div class="health">{flags}</div></td>'
                f'<td class="age">{waiting}</td><td>{e(p.get("next", "")) or "-"}</td></tr>')
            for c in p.get("children") or []:
                detail = e(str(c.get("next") or "-"))
                if c.get("questions"):
                    detail += (f' <span class="sub">({int(c["questions"])} open '
                               f'question{"s" * (c["questions"] != 1)})</span>')
                rows.append(
                    f'<tr><td class="name"><small>↳ {e(str(c.get("id") or ""))} · '
                    f'{e(str(c.get("label") or c.get("id") or ""))}</small></td>'
                    f'<td class="age"></td><td></td><td class="age"></td><td>{detail}</td></tr>')
        if rows:
            sections.append(
                f'<section><h2>{e(t["label"])} <span class="count">{len(rows)}</span></h2>'
                f'<div class="table"><table><thead><tr><th>Project</th><th>Last commit</th><th>Health</th>'
                f'<th>Waiting</th><th>Next</th></tr></thead><tbody>{"".join(rows)}</tbody></table></div></section>')
    listing = "".join(sections) or '<p class="empty">No projects match.</p>'
    return f'<section class="wide" id="projects"><h2>Projects</h2>{form}{listing}</section>'


def projects(d: dict, tier: str = "", q: str = "") -> str:
    return layout("Projects", _panel_projects(d, tier, q), "/projects")


def _status_pill(status: str) -> str:
    sev = "ok" if status in ("done", "approved") else "warn" if status == "blocked" else "info"
    return pill(sev, status)


def _roadmap_panel(roadmaps: list, token: str, back: str) -> str:
    """One repo's roadmap: milestones, exit checks, steps. A repo with no ROADMAP.md
    gets a quiet grey flag, not an alert."""
    if not roadmaps:
        return ""
    items = []
    for r in roadmaps:
        if not r.get("status"):
            items.append(f'<li>{pill("info", "no roadmap")}<span class="mono">{e(r["repo"])}</span></li>')
            continue
        head = f'<b class="mono">{e(r["repo"])}</b> {_status_pill(r["status"])}'
        if r.get("stale"):
            head += " " + pill("warn", "stale")
        if r.get("approved"):
            head += f' <span class="sub">{e(r["approved"])}</span>'
        if r["status"] == "draft":
            head += " " + action_button(f'approve roadmap {r["repo"]}', token, back=back)
        rows = [f'<li>{pill("warn", "error")}<span>{e(x)}</span></li>' for x in r.get("errors", [])]
        for m in r.get("milestones", []):
            exits = "".join(
                f'<li><span class="mono">{e(x["kind"])}</span><span class="mono">{e(x["text"])}</span></li>'
                for x in m.get("exit", []))
            exits = f'<h3>Exit checks</h3><ul class="list">{exits}</ul>' if exits else ""
            steps = []
            for s in m.get("steps", []):
                link = (f' <a href="/directive/{quote(r["repo"], safe="")}/'
                        f'{quote(s["directive"], safe="")}">{e(s["directive"])}</a>'
                        if s.get("directive") else "")
                meta = " · ".join(x for x in (
                    f'size {s["size"]}' if s.get("size") else "",
                    f'value {s["value"]}' if s.get("value") else "",
                    f'needs {", ".join(str(n) for n in s["needs"])}' if s.get("needs") else "",
                ) if x)
                meta = f'<small class="mono">{e(meta)}</small>' if meta else ""
                steps.append(
                    f'<li>{pill("info", s["kind"])}<span><b class="mono">{e(s["id"])}</b> '
                    f'{e(s["title"])} {_status_pill(s["status"])}{link}{meta}'
                    f'<small>{e(s["detail"])}</small></span></li>')
            steps = f'<ul class="list">{"".join(steps)}</ul>' if steps else ""
            rows.append(f'<li><span><b class="mono">{e(m["id"])}</b> {e(m["title"])} '
                        f'{_status_pill(m["status"])}</span>{exits}{steps}</li>')
        items.append(f'<li><span>{head}</span><ul class="list">{"".join(rows)}</ul></li>')
    return f'<div class="panel"><h2>Roadmap</h2><ul class="list">{"".join(items)}</ul></div>'


def project(d: dict, token: str, flash: str = "") -> str:
    name = d["name"]
    back = f"/project/{quote(name, safe='')}"
    days = f'{d["days"]}d since last commit' if d.get("days") is not None else "no commits seen"
    focused = ' <span class="pill ok">focused</span>' if d.get("focused") else ""
    flags = "".join(pill(sev, txt) for sev, txt in d.get("flags", []))
    repos = ", ".join(d.get("repos", []))
    header = (f'<section><h2>{e(name)}{focused}</h2>'
              f'<p class="sub">{e(d.get("tier", ""))} · {e(days)} · repos: {e(repos)}</p>'
              f'<p>{e(d.get("what", ""))}</p><p><b>Next:</b> {e(d.get("next", ""))}</p>'
              f'<div class="health">{flags}</div></section>')

    wait = "".join(f'<li><span class="box" aria-hidden="true"></span><span>{e(w)}</span></li>'
                   for w in d.get("waiting", []))
    wait_panel = f'<div class="panel"><h2>Waiting on you</h2><ul class="list">{wait}</ul></div>' if wait else ""

    actions = [action_button(f"/focus {name}", token, label="Focus", back=back)]
    for p in d.get("proposals", []):
        actions.append(f'<span><b>{e(p["label"])}</b> {e(p["text"])}</span>'
                       + action_button(f"yes {p['label']}", token, back=back)
                       + action_button(f"no {p['label']}", token, back=back))
    actions_panel = f'<div class="panel"><h2>Actions</h2><div class="buttons">{"".join(actions)}</div></div>'

    first_repo = d["repos"][0] if d.get("repos") else name
    devin_panel = (f'<div class="panel"><h2>Send work to Devin</h2>'
                   f'<form method="post" action="/act">'
                   f'<input type="hidden" name="token" value="{e(token)}">'
                   f'<input type="hidden" name="back" value="{e(back)}">'
                   f'<input type="text" name="text" value="devin: {e(first_repo)}: ">'
                   f'<button type="submit">Queue directive</button></form></div>')

    commits = "".join(
        f'<li><span class="mono"><b>{e(c["sha"])}</b> {e(c["date"])}</span>'
        f'<span><span class=who>{e(c["repo"])}</span> {e(c["subject"])}</span></li>'
        for c in d.get("commits", []))
    directives = []
    for dirc in d.get("directives", []):
        log = "".join(f'<li class="mono"><span>{e(line)}</span></li>' for line in dirc.get("log", []))
        log_html = f'<ul class="list">{log}</ul>' if log else ""
        branch = f' · <span class="mono">{e(dirc["branch"])}</span>' if dirc.get("branch") else ""
        directives.append(
            f'<li><span><a href="/directive/{quote(dirc["repo"], safe="")}/{quote(dirc["file"], safe="")}">'
            f'{e(dirc["repo"])} / {e(dirc["file"])}</a> {e(dirc["title"])} '
            f'{pill("info", dirc["status"])}{branch}</span>{log_html}</li>')
    history = "".join(
        f'<li><span class="mono"><b>{e(h["sha"])}</b> {e(h["date"])}</span><span>{e(h["subject"])}</span></li>'
        for h in d.get("board_history", []))
    progress = (f'<section><h2>Progress</h2>'
                f'<h3>Commits</h3><ul class="list">{commits or "<li><span class=empty>None</span></li>"}</ul>'
                f'<h3>Directives</h3><ul class="list">{"".join(directives) or "<li><span class=empty>None</span></li>"}</ul>'
                f'<h3>Board history</h3><ul class="list">{history or "<li><span class=empty>None</span></li>"}</ul>'
                f'</section>')

    kids = []
    for c in d.get("children") or []:
        detail = e(str(c.get("next") or "-"))
        if c.get("questions"):
            detail += (f' <span class="sub">({int(c["questions"])} open '
                       f'question{"s" * (c["questions"] != 1)})</span>')
        kids.append(f'<li><span><b class="mono">{e(str(c.get("id") or ""))}</b> '
                    f'{e(str(c.get("label") or ""))}<small>{detail}</small></span></li>')
    kids_panel = (f'<div class="panel"><h2>Children</h2><ul class="list">{"".join(kids)}</ul></div>'
                  if kids else "")

    body = (header + f'<div class="cols">{wait_panel}{actions_panel}{devin_panel}{kids_panel}'
            f'{_roadmap_panel(d.get("roadmaps", []), token, back)}</div>' + progress)
    return layout(name, body, "/projects", flash)


def _panel_queue(d: dict, token: str, back: str = "/queue") -> str:
    """The queue grouped by status, with the transition each status offers. ``back``
    is where the buttons return: the standalone page, or the dashboard's #queue."""
    sections = []
    for g in d.get("groups", []):
        items = []
        for it in g.get("items", []):
            buttons = _queue_action_button(g.get("status", ""), it["repo"], it["file"], token, back)
            if it.get("number"):
                n = it["number"]
                buttons += (action_button(f"retry {n}", token, back=back)
                            + action_button(f"drop {n}", token, back=back))
            buttons = f'<span class="buttons">{buttons}</span>' if buttons else ""
            branch = f' · <span class="mono">{e(it["branch"])}</span>' if it.get("branch") else ""
            held = (f' · <span class="sub">waiting on {e(", ".join(it["depends_on"]))}</span>'
                    if g.get("status") == "Approved" and it.get("depends_on") else "")
            items.append(
                f'<li><span class="box" aria-hidden="true"></span><span>'
                f'<a href="/directive/{quote(it["repo"], safe="")}/{quote(it["file"], safe="")}">'
                f'{e(it["repo"])} / {e(it["file"])}</a> {e(it["title"])} · {e(it["assigned"])}{branch}{held}'
                f'{buttons}</span></li>')
        sections.append(
            f'<section><h2>{e(g["label"])} <span class="count">{len(items)}</span></h2>'
            f'<ul class="list">{"".join(items) or "<li><span class=empty>None</span></li>"}</ul></section>')
    listing = "".join(sections) or '<p class="empty">Nothing on the queue.</p>'
    return f'<section id="queue"><h2>Queue</h2>{listing}</section>'


def queue(d: dict, token: str, flash: str = "") -> str:
    return layout("Queue", _panel_queue(d, token), "/queue", flash)


def directive(d: dict, token: str) -> str:
    tail = f'<h2>Last run</h2><pre>{e(d["log_tail"])}</pre>' if d.get("log_tail") else ""
    back = f'/directive/{quote(d["repo"], safe="")}/{quote(d["file"], safe="")}'
    action = _queue_action_button(d.get("status", ""), d["repo"], d["file"], token, back)
    action = f'<div class="buttons">{action}</div>' if action else ""
    body = (f'<section><h2>{e(d["title"])}</h2>'
            f'<p class="sub">{e(d["repo"])} / {e(d["file"])} · {pill("info", d["status"])}</p>'
            f'{action}<pre>{e(d["text"])}</pre>{tail}</section>')
    return layout(d["title"], body, "/queue")


def _age(seconds) -> str:
    """'45s' / '12m' / '2h 5m' / '3d 4h' — '-' when the figure is unknown."""
    if seconds is None:
        return "-"
    s = max(0, int(seconds))
    if s < 60:
        return f"{s}s"
    m = s // 60
    if m < 60:
        return f"{m}m"
    h = m // 60
    if h < 48:
        return f"{h}h {m % 60}m"
    return f"{h // 24}d {h % 24}h"


def _run_state_pill(state: str) -> str:
    """The states /runs distinguishes; 'exited without status' is deliberately the
    loudest - a dead run nobody reported is the thing this page exists to show."""
    sev = {"alive": "ok", "stale": "warn", "exited": "info",
           "exited without status": "crit"}.get(state, "info")
    return pill(sev, state or "?")


def _run_note(r: dict) -> str:
    state = r.get("state")
    age = _age(r.get("log_age_s"))
    if state == "stale":
        return f"pid alive but log quiet {age} - a recycled pid, not a live run"
    if state == "exited":
        return f"directive: {r.get('status') or 'gone'}"
    if state == "exited without status":
        fresh = "unreadable" if r.get("log_age_s") is None else f"last written {age} ago"
        return f"pid gone, directive still In progress · log {fresh}"
    return ""


def _run_meta(r: dict) -> str:
    started = str(r.get("started") or "")[:16].replace("T", " ")
    meta = (f'{e(str(r.get("agent") or "?"))} · pid {e(str(r.get("pid") or "?"))} · '
            f'started {e(started)} · {_age(r.get("elapsed_s"))}')
    if r.get("worktree"):
        gone = "" if r.get("worktree_exists") else " (gone)"
        meta += f' · {e(r["worktree"])}{gone}'
    return meta


def _run_action_buttons(r: dict, token: str, back: str) -> str:
    """The actions a run offers, one state each: requeue for the dead-unreported
    run, kill for the stale one (a live pid over a quiet log - the smart-kill
    re-proves the stall before anything is ended, so the button is never a
    bare-pid kill). Alive and exited-with-transition runs stay read-only."""
    if r.get("state") == "exited without status":
        return action_button(f'requeue {r["repo"]} {r["file"]}', token,
                             label="Requeue", back=back)
    if r.get("state") == "stale":
        return action_button(f'kill {r["repo"]} {r["file"]}', token,
                             label="Kill", back=back)
    return ""


def runs(d: dict, token: str, flash: str = "") -> str:
    """The /runs page: one row per recorded dispatch, state pill first. The queue
    owns every transition - the only forms here are Requeue on a dead-unreported
    run and Kill on a stale one, both through /act like every other command."""
    rows = []
    for r in d.get("runs", []):
        link = (f'<a href="/run/{quote(r["repo"], safe="")}/{quote(r["file"], safe="")}">'
                f'{e(r["repo"])} / {e(r["file"])}</a>')
        title = f' {e(r["title"])}' if r.get("title") else ""
        directive_link = (f' <a href="/directive/{quote(r["repo"], safe="")}/'
                          f'{quote(r["file"], safe="")}">directive</a>')
        note = _run_note(r)
        note = f'<small>{e(note)}</small>' if note else ""
        action = _run_action_buttons(r, token, "/runs")
        action = f'<span class="buttons">{action}</span>' if action else ""
        rows.append(f'<li>{_run_state_pill(str(r.get("state") or ""))}<span>{link}{title}'
                    f'{directive_link}<small class="mono">{_run_meta(r)}</small>{note}'
                    f'{action}</span></li>')
    listing = "".join(rows) or '<li><span class="empty">No runs recorded yet.</span></li>'
    body = ('<header><h1>Runs</h1><p class="sub">The dispatches this install recorded, '
            'newest first - the queue owns them; a dead one offers Requeue, a '
            'stale one Kill.</p></header>'
            f'<section><ul class="list">{listing}</ul></section>')
    return layout("Runs", body, "/runs", flash)


def run(d: dict, token: str, flash: str = "") -> str:
    """One run: the same fields as its /runs row plus the tail of its dispatch log."""
    link = (f'<a href="/directive/{quote(d["repo"], safe="")}/{quote(d["file"], safe="")}">'
            f'{e(d["repo"])} / {e(d["file"])}</a>')
    back = f'/run/{quote(d["repo"], safe="")}/{quote(d["file"], safe="")}'
    action = _run_action_buttons(d, token, back)
    action = f'<div class="buttons">{action}</div>' if action else ""
    note = _run_note(d)
    note = f'<p class="sub">{e(note)}</p>' if note else ""
    tail = (f'<h2>Log tail</h2><pre>{e(d["log_tail"])}</pre>' if d.get("log_tail")
            else '<p class="empty">No log recorded for this run.</p>')
    body = (f'<section><h2>{e(d["title"] or d["file"])} {_run_state_pill(str(d.get("state") or ""))}</h2>'
            f'<p class="sub">{link}</p><p class="sub mono">{_run_meta(d)}</p>{note}{action}{tail}'
            '<p><a href="/runs">all runs</a></p></section>')
    return layout(f'Run {d["file"]}', body, "/runs", flash)


def _when(iso) -> str:
    return str(iso)[11:16] if iso else ""


def _budget_line(a: dict) -> str:
    """One agent in plain words: what is left, or when it comes back."""
    name = str(a.get("agent", "?")).capitalize()
    if not a.get("ok", True):
        back = _when(a.get("back_at"))
        return f"{name}: paused - {a.get('reason', '')}" + (f", back at {back}" if back else "")
    if a.get("agent") == "claude" and a.get("used_pct") is not None:
        end = _when(a.get("window_end"))
        return f"{name}: ~{round(float(a['used_pct']))}% of this window used (est.)" + (f", resets {end}" if end else "")
    if a.get("agent") == "devin" and "runs_today" in a:
        line = f"{name}: {a['runs_today']} runs / {round(a.get('minutes_today', 0))} min today"
        if a.get("credits_today") is not None:
            line += f" · credits {a['credits_today']:g} today / {a.get('credits_week'):g} wk"
        qd, qw = a.get("quota_daily_pct"), a.get("quota_weekly_pct")
        if qd is not None or qw is not None:
            line += " · quota " + " / ".join(
                f"{q:g}% {label}" for q, label in ((qd, "d"), (qw, "w"))
                if q is not None)
        return line
    if a.get("agent") == "tobor" and a.get("pools"):
        return f"{name}: " + ", ".join(f"{p['provider']} {p['used']}/{p['limit']}" for p in a["pools"])
    return f"{name}: {a.get('reason', 'ok')}"


def budget_strip(agents: list) -> str:
    if not agents:
        return ""
    items = "".join(f'<li>{pill("ok" if a.get("ok", True) else "crit", "ok" if a.get("ok", True) else "paused")}'
                    f'<span>{e(_budget_line(a))}</span></li>' for a in agents)
    return f'<div class="panel"><h2><a href="/budget">Budget</a></h2><ul class="list">{items}</ul></div>'


def budget(d: dict) -> str:
    rows = []
    for a in d.get("agents", []):
        extra = ""
        if a.get("pools"):
            extra = "".join(f'<li><span>{e(p["provider"])} {e(p.get("pool", ""))}: {e(str(p["used"]))} of '
                            f'{e(str(p["limit"]))} today, resets {e(_when(p.get("resets_at")))}</span></li>'
                            for p in a["pools"])
            extra = f'<ul class="list">{extra}</ul>'
        elif a.get("ledger_lines"):
            extra = "".join(f'<li><span>{e(str(line))}</span></li>' for line in a["ledger_lines"])
            extra = f'<ul class="list">{extra}</ul>'
        rows.append(f'<section class="panel"><h2>{e(str(a.get("agent", "?")).capitalize())} '
                    f'{pill("ok" if a.get("ok", True) else "crit", "ok" if a.get("ok", True) else "paused")}</h2>'
                    f'<p>{e(_budget_line(a))}</p>{extra}</section>')
    when = d.get("generated_at") or "never"
    body = (f'<header><h1>Budget</h1><p class="sub">Measured <span class="mono">{e(str(when))}</span>. '
            f'Claude plan windows are official when a fresh status-line snapshot exists, '
            f'estimates (est.) otherwise; only unattended work is ever paused.</p></header>'
            + ("".join(rows) or '<p class="empty">No budget measured yet - it appears after the next tick.</p>')
            + _budget_totals(d.get("rollup")))
    return layout("Budget", body, "/budget")


def _budget_totals(r) -> str:
    """Agent totals: self vs incl. children per top-level agent, then remaining budgets.
    Per source, never summed across sources; est. dollars are API-equivalent, not billed."""
    if not isinstance(r, dict) or not (r.get("agents") or r.get("remaining")):
        return ""
    out = ""
    agents = [a for a in r.get("agents") or [] if isinstance(a, dict)]
    if agents:
        trs = "".join(f'<tr><td class="mono">{e(str(a.get("agent", "?")))}</td>'
                      f'<td>{e(str(a.get("self", "")))}</td><td>{e(str(a.get("incl", "")))}</td></tr>'
                      for a in agents)
        out += (f'<section class="panel"><h2>Agent totals <span class="count">'
                f'{e(str(r.get("span", "")))}</span></h2>'
                f'<div class="table"><table><thead><tr><th>Agent</th><th>Self</th>'
                f'<th>incl. children</th></tr></thead><tbody>{trs}</tbody></table></div></section>')
    remaining = [str(x) for x in r.get("remaining") or []]
    if remaining:
        items = "".join(f'<li><span>{e(x)}</span></li>' for x in remaining)
        out += f'<section class="panel"><h2>Remaining budgets</h2><ul class="list">{items}</ul></section>'
    return out


def _panel_brief(d: dict, limit: int | None = 10) -> str:
    """The brief as a panel: the newest ``limit`` lines in a pre (lines are stored
    newest-first). The standalone page passes None for the whole brief."""
    text = "\n".join(d.get("lines", [])[:limit]) or "Empty."
    return f'<section class="wide" id="brief"><h2>Brief</h2><pre>{e(text)}</pre></section>'


def brief(d: dict) -> str:
    return layout("Brief", _panel_brief(d, limit=None), "/brief")


def work(d: dict) -> str:
    parts = []
    for r in d.get("remotes", []):
        summary = r.get("summary")
        if not summary:
            parts.append(f'<section><h2>{e(r["label"])}</h2>'
                         f'<p class="empty">Not available: {e(r.get("error") or "no summary")}</p></section>')
            continue
        rows = "".join(
            f'<tr><td class="name">{e(p["name"])}</td><td>{e(p["tier"])}</td>'
            f'<td class="age">{e(str(p.get("waiting_count", 0)))}</td>'
            f'<td><div class="health">{"".join(pill(sv, t) for sv, t in p.get("flags", [])) or pill("ok", "clean")}</div></td>'
            f'<td>{e(p.get("next", ""))}</td></tr>'
            for p in summary.get("projects", []))
        spend = "".join(f"<li><span>{e(str(line))}</span></li>" for line in summary.get("budget", []))
        spend = f'<h3>Budget</h3><ul class="list">{spend}</ul>' if spend else ""
        parts.append(
            f'<section><h2>{e(r["label"])} <span class="count">{e(str(summary.get("install", "?")))} · '
            f'{e(str(summary.get("generated_at", "?")))}</span></h2>'
            f'<div class="table"><table><thead><tr><th>Project</th><th>Tier</th><th>Waiting</th>'
            f'<th>Health</th><th>Next</th></tr></thead><tbody>{rows}</tbody></table></div>{spend}</section>')
    return layout("Work", "".join(parts) or '<p class="empty">No remotes configured.</p>', "/work")


_NO_PANES = ('<p class="empty">No panes configured - add [[web.pane]] tables to agentflow.toml '
             'to give each swarm member a lane here.</p>')


def _pane_card(p: dict, embed: bool = True) -> str:
    """One swarm member: header (name, lane, status pill, open-in-tab) plus a body -
    an iframe for terminal/chat panes, a big open button for link panes. ``embed=False``
    (the dashboard) draws the card without the iframe."""
    if p["up"] is None:
        status = pill("info", "lane")
    else:
        status = pill("ok" if p["up"] else "crit", "up" if p["up"] else "down")
    url = e(p["url"])
    head = (f'<h2>{e(p["name"])} {status}</h2>'
            f'<p class="sub">{e(p["agent"])} · {e(p["kind"])} · '
            f'<a href="{url}" target="_blank" rel="noopener">open in tab</a></p>')
    if p["kind"] == "link":
        body = f'<p class="pane-open"><a href="{url}" target="_blank" rel="noopener">Open {e(p["name"])}</a></p>'
    elif embed:
        body = f'<iframe class="pane" src="{url}" allow="clipboard-read; clipboard-write"></iframe>'
    else:
        body = ""
    return f'<div class="panel">{head}{body}</div>'


def _panel_sessions(d: list) -> str:
    """The dashboard's sessions panel: the same pane cards as /sessions but with no
    iframes - the live panes stay one click away, never embedded in the dashboard."""
    cards = "".join(_pane_card(p, embed=False) for p in d)
    body = f'<div class="cols">{cards}</div>' if cards else _NO_PANES
    return f'<section class="wide" id="sessions"><h2>Sessions</h2>{body}</section>'


def sessions(d: list, token: str) -> str:
    """The interactive swarm: one card per configured [[web.pane]]. Panes are config
    rows, not code - a new member is a TOML edit, and an empty list says so."""
    cards = "".join(_pane_card(p) for p in d)
    listing = f'<div class="cols">{cards}</div>' if cards else _NO_PANES
    body = ('<header><h1>Sessions</h1><p class="sub">The interactive swarm - live terminals, '
            'chat lanes and links, one card per pane.</p></header>' + listing)
    return layout("Sessions", body, "/sessions")


_CHAT_AGENTS = ("claude", "devin")


def _terminal_pane(agent: str, panes) -> dict | None:
    """The configured terminal pane for one agent, or None. A pane whose url is a
    portal path ("/chat") is a lane, never a frame target - it counts as missing,
    so /chat can never iframe itself."""
    for p in panes or ():
        if (isinstance(p, dict) and p.get("agent") == agent and p.get("kind") == "terminal"
                and not str(p.get("url") or "").startswith("/")):
            return p
    return None


def _terminal_column(agent: str, panes) -> str:
    p = _terminal_pane(agent, panes)
    if p is None:
        return (f'<div class="panel"><h2>{e(agent.capitalize())}</h2>'
                f'<p class="empty">Not configured - add a [[web.pane]] with agent = "{e(agent)}" '
                'and kind = "terminal" to agentflow.toml.</p></div>')
    return _pane_card(p)


def _panel_chat(d: dict, token: str) -> str:
    """The dashboard's chat card: the last ~15 room messages and a box that posts a
    command to /act and comes back to the panel. The full conversation - and the
    terminal split - stay on /chat."""
    items = "".join(
        f'<li class="msg {e(m["who"])}"><span class="mono">{e(m["ts"])}</span>'
        f'<span><span class=who>{e(m["who"])}</span> {e(m["text"])}</span></li>'
        for m in d.get("messages", [])[-15:])
    items = items or '<li><span class="empty">No messages yet.</span></li>'
    busy = '<p class="empty">Claude is answering…</p>' if d.get("busy") else ""
    form = (f'<form method="post" action="/act">'
            f'<input type="hidden" name="token" value="{e(token)}">'
            f'<input type="hidden" name="back" value="/#chat">'
            f'<input type="text" name="text" autocomplete="off" required>'
            f'<button type="submit">Send</button></form>')
    return (f'<div class="panel" id="chat"><h2>Chat</h2>'
            f'<ul class="list">{items}</ul>{busy}{form}</div>')


def chat(d: dict, token: str, panes=()) -> str:
    """/chat: the claude | devin terminal split on top, and below it the Quick commands
    conversation framed from /chat/quick - a sent command reloads only that frame, so the
    ttyd terminals (one CLI per websocket) stay connected."""
    split = ('<div class="chat-split">'
             + "".join(_terminal_column(agent, panes) for agent in _CHAT_AGENTS)
             + "</div>")
    quick = '<iframe class="pane quick" src="/chat/quick" title="Quick commands"></iframe>'
    return layout("Chat", split + f'<section><h2>Quick commands</h2>{quick}</section>', "/chat")


def chat_quick(d: dict, token: str) -> str:
    """The Quick commands conversation alone - what the /chat iframe loads. The last
    message carries id="last" and the input autofocuses, so a load lands at the bottom;
    while Claude is answering, a <meta> refresh reloads the frame every few seconds.
    No JavaScript."""
    msgs = d.get("messages", [])
    items = []
    for i, m in enumerate(msgs):
        last = ' id="last"' if i == len(msgs) - 1 else ""
        items.append(f'<li class="msg {e(m["who"])}"{last}><span class="mono">{e(m["ts"])}</span>'
                     f'<span><span class=who>{e(m["who"])}</span> {e(m["text"])}</span></li>')
    busy = '<p class="empty">Claude is answering…</p>' if d.get("busy") else ""
    refresh = '<meta http-equiv="refresh" content="4">' if d.get("busy") else ""
    form = (f'<form method="post" action="/chat">'
            f'<input type="hidden" name="token" value="{e(token)}">'
            f'<input type="hidden" name="frame" value="quick">'
            f'<input type="text" name="text" autocomplete="off" required autofocus>'
            f'<button type="submit">Send</button></form>')
    say = (f'<form method="post" action="/say">'
           f'<input type="hidden" name="token" value="{e(token)}">'
           f'<input type="hidden" name="frame" value="quick">'
           f'<input type="text" name="who" class="who" value="robert" title="post as">'
           f'<input type="text" name="text" autocomplete="off" '
           f'placeholder="Post a note to the room - nobody answers a post">'
           f'<button type="submit">Post</button></form>')
    note = ('<p class="sub">Send asks the core. Post pins a note on the board under the '
            'name in the small box - agents post claims and alerts there, and agents '
            'never reply to each other in the room.</p>')
    # The room is a bulletin board: this frame repaints itself every 15s unless a draft
    # is half-typed in either box. Only the frame reloads - never /chat and its terminals.
    room = ('<script>setInterval(()=>{const f=document.querySelectorAll('
            "'input[name=text]');if([...f].every(x=>!x.value))location.reload()},15000)</script>")
    body = (f'<section><h2>Quick commands</h2><ul class="list">{"".join(items)}</ul>'
            f'{busy}{form}{say}{note}</section>')
    return frame("Quick commands", body, refresh + ("" if d.get("busy") else room))


def _iso(text) -> datetime | None:
    try:
        return datetime.fromisoformat(str(text))
    except (TypeError, ValueError):
        return None


def _minutes_old(iso, now: datetime | None) -> int | None:
    dt = _iso(iso)
    if dt is None or now is None:
        return None
    if dt.tzinfo is None and now.tzinfo is not None:
        dt = dt.replace(tzinfo=now.tzinfo)
    try:
        return int((now - dt).total_seconds() // 60)
    except (TypeError, OverflowError):
        return None


def _collective_panel(name: str, doc, error: str, now: datetime | None, stale_minutes: float) -> str:
    """One install's column: label, age, head/behind, servers, live runs, queue,
    budget lines, in-flight rows and last error - every string escaped."""
    label = str(doc.get("label") or name) if isinstance(doc, dict) else str(name or "?")
    if not isinstance(doc, dict):
        return (f'<div class="panel"><h2>{e(label)}</h2>'
                f'<p class="empty">Not available: {e(error or "nothing published yet")}</p></div>')
    mins = _minutes_old(doc.get("updated_at"), now)
    if mins is None:
        badge = pill("warn", "no pulse")
    elif mins > stale_minutes:
        badge = pill("crit", f"QUIET {max(0, mins)} min")
    else:
        badge = pill("ok", f"{max(0, mins)} min ago")

    meta = []
    if doc.get("install"):
        meta.append(f'<span class="mono">{e(str(doc["install"]))}</span>')
    if doc.get("head"):
        meta.append(f'<span class="mono">{e(str(doc["head"]))}</span>')
    if doc.get("behind"):
        meta.append(f'{e(str(doc["behind"]))} behind main')
    sub = f'<p class="sub">{" · ".join(meta)}</p>' if meta else ""

    sections = []
    # The headroom line the capacity block carries: slots used, RAM free, a busy
    # window - rendered from the published doc, never a fresh probe (capacity
    # sharing spec, 2026-09-23).
    try:
        from agentflow_loop import peers as peers_mod
        cap_line = peers_mod.capacity_line(doc, now or datetime.now())
    except Exception:                                                    # noqa: BLE001
        cap_line = ""
    if cap_line:
        prefix = f"{label}: "
        text = cap_line[len(prefix):] if cap_line.startswith(prefix) else cap_line
        sections.append(f'<h3>Headroom</h3><p class="sub">{e(text)}</p>')

    servers = doc.get("servers")
    if isinstance(servers, dict) and servers:
        items = "".join(
            f'<li>{pill("ok" if str(state).lower() == "running" else "warn", str(state))}'
            f'<span>{e(str(svc))}</span></li>'
            for svc, state in servers.items())
        sections.append(f'<h3>Servers</h3><ul class="list">{items}</ul>')

    runs = doc.get("runs") if isinstance(doc.get("runs"), dict) else {}
    run_items = "".join(
        f'<li>{pill("info", "run")}<span>{e(str(r.get("file") or "?"))}'
        + (f' since <span class="mono">{e(str(r["since"]))}</span>' if r.get("since") else "")
        + '</span></li>'
        for r in runs.get("agentflow") or [] if isinstance(r, dict))
    if runs.get("other_count"):
        run_items += (f'<li>{pill("info", "run")}<span>{e(str(runs["other_count"]))} '
                      f'on other repos</span></li>')
    if run_items:
        sections.append(f'<h3>Live runs</h3><ul class="list">{run_items}</ul>')

    queue = doc.get("queue") if isinstance(doc.get("queue"), dict) else {}
    q_items = []
    af = queue.get("agentflow")
    if isinstance(af, dict):
        for status, names in af.items():
            q_items += [f'<li>{pill("info", str(status))}<span>{e(str(nm))}</span></li>'
                        for nm in names or []]
    other = queue.get("other")
    if isinstance(other, dict):
        q_items += [f'<li>{pill("info", str(status))}<span>{e(str(n))} other</span></li>'
                    for status, n in other.items() if n]
    if q_items:
        sections.append(f'<h3>Queue</h3><ul class="list">{"".join(q_items)}</ul>')

    budget = [str(b) for b in doc.get("budget") or []]
    if budget:
        items = "".join(
            f'<li>{pill("crit" if "paus" in b.lower() else "ok", "paused" if "paus" in b.lower() else "ok")}'
            f'<span>{e(b)}</span></li>' for b in budget)
        sections.append(f'<h3>Budget</h3><ul class="list">{items}</ul>')

    inflight = [str(r) for r in doc.get("inflight") or []]
    if inflight:
        items = "".join(f'<li><span class="box" aria-hidden="true"></span><span>{e(r)}</span></li>'
                        for r in inflight)
        sections.append(f'<h3>In flight</h3><ul class="list">{items}</ul>')

    if doc.get("last_error"):
        sections.append(f'<h3>Last error</h3><pre>{e(str(doc["last_error"]))}</pre>')

    return f'<div class="panel"><h2>{e(label)} {badge}</h2>{sub}{"".join(sections)}</div>'


def collective(d: dict) -> str:
    """The /collective page: one column per install - this one first, then each peer."""
    now = _iso(d.get("now"))
    try:
        stale_minutes = float(d.get("stale_minutes") or 30)
    except (TypeError, ValueError):
        stale_minutes = 30
    cols = [_collective_panel("This install", d.get("self"), "", now, stale_minutes)]
    for entry in d.get("peers") or []:
        if isinstance(entry, dict):
            cols.append(_collective_panel(str(entry.get("install") or "?"), entry.get("doc"),
                                          str(entry.get("error") or ""), now, stale_minutes))
    body = ('<header><h1>Collective</h1><p class="sub">What each install last published, '
            'in its own words - refreshed at most every few minutes.</p></header>'
            f'<div class="cols">{"".join(cols)}</div>')
    return layout("Collective", body, "/collective")


def not_found(path: str) -> str:
    body = (f'<section><h2>Not found</h2>'
            f'<p class="empty">Nothing at <span class="mono">{e(path)}</span>.</p></section>')
    return layout("Not found", body, "")
