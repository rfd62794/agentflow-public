"""The page: ONE self-contained HTML fragment. A top-level <title> and <style>, then the body
content - no <html>/<head>/<body> tags, so the overseer can publish it as an artifact page.

No external requests of any kind (no fonts, CDN, images or links): every dynamic string goes
through html.escape, and decision `links` are printed as text. Light and dark come from CSS
variables: the OS preference by default, `:root[data-theme]` to force one."""

from __future__ import annotations

from html import escape

from .model import QUEUE_CODES, Desk, RepoEntry

_CSS = """
:root{--bg:#f5f6f4;--surface:#fff;--fg:#1d2321;--muted:#5d6763;--line:#d9ddd9;--accent:#1f6f5c;--accent-soft:#e2efea;
--crit:#b3261e;--crit-soft:#f8e3e1;--warn:#9a5b00;--warn-soft:#f7ecd9;--ok:#2e6b33;--ok-soft:#e3f0e3;
--f-body:system-ui,-apple-system,"Segoe UI",sans-serif;--f-mono:ui-monospace,Consolas,monospace}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){--bg:#141917;--surface:#1c2320;--fg:#e4e9e6;--muted:#9aa5a0;--line:#2f3935;--accent:#5fc0a3;--accent-soft:#1f3830;
--crit:#f08b82;--crit-soft:#3a1f1d;--warn:#e3b263;--warn-soft:#3a2e1a;--ok:#86c98b;--ok-soft:#1f3322;color-scheme:dark}}
:root[data-theme="dark"]{--bg:#141917;--surface:#1c2320;--fg:#e4e9e6;--muted:#9aa5a0;--line:#2f3935;--accent:#5fc0a3;--accent-soft:#1f3830;
--crit:#f08b82;--crit-soft:#3a1f1d;--warn:#e3b263;--warn-soft:#3a2e1a;--ok:#86c98b;--ok-soft:#1f3322;color-scheme:dark}
body{background:var(--bg);color:var(--fg);font-family:var(--f-body);font-size:14px;line-height:1.5;margin:0}
.wrap{max-width:1180px;margin:0 auto;padding:28px 16px 56px;display:flex;flex-direction:column;gap:28px}
h1,h2,h3{margin:0;font-weight:600}h1{font-size:1.8rem}h2{font-size:1.2rem}h3{font-size:1rem}
.eyebrow{font-family:var(--f-mono);font-size:.72rem;letter-spacing:.06em;text-transform:uppercase;color:var(--muted)}
.lede,.note{color:var(--muted);margin:4px 0 0}.note{font-size:.86rem}
.strip{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px}
.stat{background:var(--surface);border:1px solid var(--line);border-radius:6px;padding:10px 14px;display:flex;flex-direction:column}
.stat b{font-family:var(--f-mono);font-size:1.5rem;font-weight:500}.stat span{color:var(--muted);font-size:.82rem}
.stat.crit b{color:var(--crit)}.stat.warn b{color:var(--warn)}
section{display:flex;flex-direction:column;gap:10px}
.cols{display:grid;grid-template-columns:1fr 1fr;gap:24px}.cols>*{min-width:0}
@media (max-width:820px){.cols{grid-template-columns:1fr}}
ol.asks,ul.plain{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:8px}
ol.asks li{background:var(--surface);border:1px solid var(--line);border-left:4px solid var(--line);border-radius:4px;padding:9px 12px;display:flex;flex-direction:column;gap:2px}
ol.asks li.critical,ol.asks li.crit{border-left-color:var(--crit)}ol.asks li.high,ol.asks li.warn{border-left-color:var(--warn)}
.t{font-weight:600}.d{color:var(--muted);font-size:.86rem;overflow-wrap:anywhere}
code{font-family:var(--f-mono);font-size:.82em;background:var(--accent-soft);padding:1px 4px;border-radius:3px;overflow-wrap:anywhere}
.pill{display:inline-block;font-family:var(--f-mono);font-size:.7rem;padding:1px 7px;border-radius:10px;white-space:nowrap}
.pill.crit{background:var(--crit-soft);color:var(--crit)}.pill.warn{background:var(--warn-soft);color:var(--warn)}
.pill.ok{background:var(--ok-soft);color:var(--ok)}.pill.mute{background:var(--accent-soft);color:var(--accent)}
.box{background:var(--surface);border:1px solid var(--line);border-radius:6px;padding:12px 14px;display:flex;flex-direction:column;gap:8px}
.bar{display:grid;grid-template-columns:120px 1fr 40px;gap:10px;align-items:center;font-size:.86rem}
.track{height:10px;background:var(--accent-soft);border-radius:5px;overflow:hidden}.fill{height:100%;background:var(--accent)}
.n{font-family:var(--f-mono);text-align:right}
.tablebox{overflow-x:auto;border:1px solid var(--line);border-radius:6px;background:var(--surface)}
table{border-collapse:collapse;width:100%;min-width:780px;font-size:.85rem}
th{font-family:var(--f-mono);font-size:.7rem;text-transform:uppercase;letter-spacing:.05em;color:var(--muted);text-align:left;font-weight:500;padding:8px 10px;border-bottom:1px solid var(--line);white-space:nowrap}
td{padding:8px 10px;border-bottom:1px solid var(--line);vertical-align:top}tr:last-child td{border-bottom:0}
td.repo{font-weight:600;white-space:nowrap}td.num{font-family:var(--f-mono);white-space:nowrap}
td .sub{display:block;color:var(--muted);font-size:.8rem}
details{border-top:1px solid var(--line);padding-top:10px}
summary{cursor:pointer;font-size:1.05rem;font-weight:600;padding:4px 0}summary .count{color:var(--muted);font-family:var(--f-mono);font-size:.8rem;font-weight:400}
details[open] summary{margin-bottom:8px}
footer{color:var(--muted);font-size:.8rem;border-top:1px solid var(--line);padding-top:12px}
"""


def _e(value) -> str:
    return escape("" if value is None else str(value), quote=True)


def _pill(sev: str, text: str) -> str:
    cls = {"crit": "crit", "warn": "warn", "info": "mute"}.get(sev, "mute")
    return f'<span class="pill {cls}">{_e(text)}</span>'


def _stat(value, label, cls="") -> str:
    return f'<div class="stat {cls}"><b>{_e(value)}</b><span>{_e(label)}</span></div>'


def _strip(desk: Desk) -> str:
    s = desk.summary()
    prs = "n/a" if s["open_prs"] is None else s["open_prs"]
    return '<div class="strip">' + "".join([
        _stat(s["repos"], f"repos, {s['themes']} themes"),
        _stat(prs, "open PRs" + ("" if desk.network else " (no network)"), "warn" if s["open_prs"] else ""),
        _stat(s["review_rows"], "queue rows in Review", "warn" if s["review_rows"] else ""),
        _stat(s["blocked_rows"], "Blocked rows", "crit" if s["blocked_rows"] else ""),
        _stat(s["decisions_open"], "open decisions", "warn" if s["decisions_open"] else ""),
        _stat(s["attention"], "repos need attention", "warn" if s["attention"] else ""),
    ]) + "</div>"


def _decision_li(d, show_date: bool) -> str:
    cls = d.urgency if d.urgency in ("critical", "high") else ""
    tag = _pill("crit" if d.urgency == "critical" else "warn" if d.urgency == "high" else "info",
                d.urgency) if d.status == "open" else _pill("ok", d.status)
    when = f" {_e(d.decided_on)}" if show_date and d.decided_on else ""
    links = "".join(f" <code>{_e(x)}</code>" for x in d.links)
    detail = f'<span class="d">{_e(d.detail)}{links}</span>' if d.detail or links else ""
    return f'<li class="{cls}"><span class="t">{_e(d.title)} {tag}{when}</span>{detail}</li>'


def _decisions(desk: Desk) -> str:
    by = desk.decisions_by_status()
    out = ['<section><h2>Needs you <span class="eyebrow">open, ranked</span></h2>']
    out.append('<ol class="asks">' + "".join(_decision_li(d, False) for d in by["open"])
               + "</ol>" if by["open"] else '<p class="note">Nothing open.</p>')
    done = by["decided"] + by["done"]
    if done:
        out.append("<h3>Decided</h3><ol class=\"asks\">"
                   + "".join(_decision_li(d, True) for d in done) + "</ol>")
    return "".join(out) + "</section>"


def _bar(label, n, total) -> str:
    pct = 0 if not total else round(100 * n / total)
    return (f'<div class="bar"><span>{_e(label)}</span><div class="track">'
            f'<div class="fill" style="width:{pct}%"></div></div><span class="n">{_e(n)}</span></div>')


def _harness(desk: Desk) -> str:
    h, pile = desk.harness, desk.harness.review_pile or {}
    out = ['<section><h2>Harness</h2><div class="box">']
    tri = pile.get("triage")
    if tri:
        total = sum(tri.values())
        out.append(f'<div class="eyebrow">Review pile, {_e(total)} rows labelled</div>')
        out += [_bar(k, v, total) for k, v in tri.items()]
    else:
        out.append(f'<div class="eyebrow">Review pile</div><div>{_e(pile.get("rows", 0))} rows '
                   "in Review across the workspace (not labelled)</div>")
    if pile.get("by_repo"):
        out.append('<div class="d">' + ", ".join(f"{_e(k)} {_e(v)}" for k, v in pile["by_repo"].items())
                   + "</div>")
    if pile.get("oldest"):
        out.append('<div class="d">oldest: ' + ", ".join(
            f"{_e(o['repo'])}/{_e(o['row'])} {_e(o['days'])}d" for o in pile["oldest"]) + "</div>")
    runs = h.live_runs or {}
    if runs:
        out.append(f'<div><b>{_e(runs.get("live", 0))}</b> live dispatch runs</div>')
    if h.autopilot:
        out.append(f"<div><code>{_e(h.autopilot)}</code></div>")
    if h.budget_lines:
        out.append('<div class="d">' + "<br>".join(_e(x) for x in h.budget_lines) + "</div>")
    return "".join(out) + "</div></section>"


def _attention(desk: Desk) -> str:
    rows = desk.attention(12)
    if not rows:
        return ""
    items = "".join(
        f'<li class="{_e(r.risk)}"><span class="t">{_e(r.name)}</span>'
        f'<span class="d">{" ".join(_pill(f.severity, f.text) for f in r.flags if f.severity != "info")}'
        "</span></li>" for r in rows)
    return f'<section><h2>Attention <span class="eyebrow">worst first</span></h2><ol class="asks">{items}</ol></section>'


def _state(r: RepoEntry) -> str:
    bits = [f"<code>{_e(r.branch)}</code>" if r.branch else "detached HEAD"]
    if r.upstream is None and r.branch:
        bits.append("no upstream")
    if r.behind:
        bits.append(f"{r.behind} behind")
    if r.ahead:
        bits.append(f"{r.ahead} ahead")
    if r.ahead_of_base:
        bits.append(f"{r.ahead_of_base} not on origin/{_e(r.base_branch)}")
    bits.append("clean" if r.dirty == 0 else "dirty ?" if r.dirty is None else f"{r.dirty} dirty")
    return ", ".join(bits)


def _prs(r: RepoEntry) -> str:
    if r.prs is None:
        return f'<span class="d">{_e(r.prs_note or "n/a")}</span>'
    return _e(len(r.prs)) + (f'<span class="sub">{_e(r.prs_note)}</span>' if r.prs_note else "")


def _queue(r: RepoEntry) -> str:
    if r.queue is None:
        return '<span class="d">hands off</span>'
    return _e(r.queue.code_line())


def _next(r: RepoEntry) -> str:
    pills = " ".join(_pill(f.severity, f.text) for f in r.flags)
    q = r.queue
    extra = ""
    if q and q.blocked:
        extra += f'<span class="sub">Blocked: {", ".join(_e(b["row"]) for b in q.blocked[:3])}</span>'
    if q and q.oldest_review:
        extra += ('<span class="sub">oldest Review: '
                  + ", ".join(f"{_e(o['row'])} {_e(o['days'])}d" for o in q.oldest_review) + "</span>")
    return pills + extra


def _theme(name: str, rows: list[RepoEntry]) -> str:
    body = "".join(
        f'<tr><td class="repo">{_e(r.name)}</td>'
        f'<td>{_e(r.purpose)}<span class="sub">last: {_e(r.last_commit_subject[:90])}'
        f' ({_e(r.last_commit_days)}d)</span></td>'
        f"<td>{_state(r)}</td><td class=\"num\">{_prs(r)}</td>"
        f'<td class="num">{_queue(r)}</td><td>{_next(r)}</td></tr>' for r in rows)
    return (f'<details open><summary>{_e(name)} <span class="count">{len(rows)} repos</span></summary>'
            '<div class="tablebox"><table><thead><tr><th>Repo</th><th>What it does</th><th>State</th>'
            f"<th>Open PRs</th><th>Queue</th><th>Flags</th></tr></thead><tbody>{body}</tbody></table></div></details>")


def _findings(desk: Desk) -> str:
    if not desk.findings:
        return ""
    items = "".join(f"<li>{_pill(f.severity, f.where)} {_e(f.text)}</li>" for f in desk.findings)
    return f'<section><h2>Findings</h2><ul class="plain">{items}</ul></section>'


def render(desk: Desk) -> str:
    s = desk.summary()
    skipped = ", ".join(_e(x["name"]) for x in desk.skipped) or "none"
    themes = "".join(_theme(n, rows) for n, rows in desk.themes())
    return (
        "<title>Work Desk</title>\n<style>" + _CSS + "</style>\n"
        '<div class="wrap">\n<div class="hdr"><div class="eyebrow">updated ' + _e(desk.generated_at)
        + '</div><h1>Work Desk</h1><p class="lede">Every work repo, what is blocking the queue and '
        "what only a person can decide. Collected read-only from local checkouts, the queue and "
        + ("GitHub PR lists" if desk.network else "local state (network skipped)")
        + ".</p></div>\n" + _strip(desk)
        + '\n<div class="cols">' + _decisions(desk) + _harness(desk) + "</div>\n"
        + _attention(desk)
        + f'\n<section><h2>Repos by theme <span class="eyebrow">{_e(s["repos"])} repos - counts: '
        "D Draft, Q Queued, A Approved, IP In progress, R Review, B Blocked, Dn Done, L legacy"
        f"</span></h2>{themes}</section>\n" + _findings(desk)
        + f"\n<footer>Not shown: {skipped}. No git fetch was run, so ahead/behind counts are as of "
        "each repo's last fetch.</footer>\n</div>\n")
