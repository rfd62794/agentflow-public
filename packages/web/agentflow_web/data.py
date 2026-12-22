"""The loaders behind the pages: one function per page, building the dicts pages.py renders.

Everything a page needs is read from the install's own files - the board, the daily
board-snapshot.json the board pass writes, the directive queue's own scan, the decisions
numbering, the brief and web-chat.jsonl - so a page request never scans the workspace's
git health itself. The only git calls are the ones a project page makes for that project's
repos and the board file's history. Nothing here writes: the one exception is inside
`agentflow_loop.decisions.number`, which persists the pending-decision numbering it is
handed, exactly as the Telegram path already does.
"""

from __future__ import annotations

import json
import os
import subprocess
import urllib.error
import urllib.request
from datetime import date as _date, datetime
from pathlib import Path

from agentflow_board import model, render, roadmap, summary
from agentflow_chat.conversation import Sessions
from agentflow_loop import decisions
from directive_queue_mcp import gates, runner, scanner, store

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
_QUEUE_STATUSES = tuple(status for status, _ in render.QUEUE_GROUPS)
# Snapshot notes are the board's own words, not a project's - the attention panel's
# `who` slot gets the name of whoever the note is about.
_NOTE_WHO = "board"


def _git(path: Path, *args: str) -> str:
    try:
        r = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
                           creationflags=_NO_WINDOW)
    except OSError:
        return ""
    return r.stdout if r.returncode == 0 else ""


def _log_lines(text: str) -> list[tuple[str, str, str]]:
    """(sha, date, subject) per line of `git log --format=%h%x09%ad%x09%s`."""
    out = []
    for line in text.splitlines():
        parts = line.split("\t", 2)
        if len(parts) == 3:
            out.append((parts[0], parts[1], parts[2]))
    return out


def _board(settings) -> model.Board | None:
    """The board file, or None when there isn't one or it cannot be read. A broken board
    must not take every page down - the pages just show an empty install."""
    path = settings.board_file
    if not path:
        return None
    try:
        return model.Board.load(Path(path))
    except Exception:
        return None


def _snapshot(settings) -> dict:
    """board-snapshot.json, normalised. A missing or unreadable one means the board never
    ran: no rows, no proposals, no notes, generated_at ""."""
    try:
        raw = json.loads((Path(settings.state_dir) / "board-snapshot.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    return {
        "generated_at": str(raw.get("generated_at") or ""),
        "rows": [r for r in raw.get("rows") or [] if isinstance(r, dict)],
        "proposals": [list(p)[:3] for p in raw.get("proposals") or []
                      if isinstance(p, (list, tuple)) and len(p) >= 3],
        "notes": [list(n)[:2] for n in raw.get("notes") or []
                  if isinstance(n, (list, tuple)) and len(n) >= 2],
    }


def _open_prs(settings) -> list:
    """open-prs.json, with _snapshot's normalize-or-empty discipline: an unreadable or
    missing file, non-dict JSON or non-dict rows all degrade to []. Only rows with a
    url are kept - a PR the site cannot link to is not a review item."""
    try:
        raw = json.loads((Path(settings.state_dir) / "open-prs.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        return []
    return [p for p in raw.get("prs") or [] if isinstance(p, dict) and p.get("url")]


def _directives(settings) -> list:
    """The queue's own scan: only directives carrying a queue block, and never a protected repo."""
    return [d for d in scanner.scan_workspace(Path(settings.workspace))
            if d.has_queue_block and d.repo not in settings.protected]


def _decisions(settings, directives) -> list:
    def unmet(repo, file):
        """The gate's view of a directive's `Depends on` rows - read-only, so a page
        load only reports holds, never opens one."""
        path = Path(settings.workspace) / repo / "docs" / "directives" / file
        state = store.read_state(path) if path.is_file() else None
        if state is None:
            return [f"{file}: not found"]
        return gates.unmet(repo, state, Path(settings.workspace), gates.default_seams(), file=file)
    return decisions.number(decisions.pending(directives, unmet=unmet),
                            Path(settings.decisions_file))


def _queue_item(d, numbers: dict) -> dict:
    qname = getattr(d, "queue_name", "") or d.path.name
    return {"repo": d.repo, "file": qname, "title": d.title,
            "assigned": d.assigned_to or "", "branch": d.branch or "",
            "depends_on": list(getattr(d, "depends_on", ()) or ()),
            "number": numbers.get((d.repo, qname), "")}


def _flags(row: dict) -> list:
    return [list(f)[:2] for f in row.get("flags") or [] if isinstance(f, (list, tuple))]


_SEV_RANK = {"crit": 0, "warn": 1, "info": 2}


def _attention(p: dict) -> tuple:
    """Attention-first order inside a tier: flagged rows first (crit > warn > info),
    then the freshest commit (rows with no local signal last), then name."""
    worst = min((_SEV_RANK.get(sev, 3) for sev, _ in p["flags"]), default=3)
    return (worst, p["days"] if p["days"] is not None else 9999, p["name"].lower())


def _exit_check(entry: dict) -> dict:
    """One roadmap exit check as {kind, text}: test/file are plain strings, a grep is
    "pattern in path". Anything unexpected is shown raw rather than dropped."""
    kind, value = next(iter(entry.items())) if isinstance(entry, dict) and entry else ("?", entry)
    if kind == "grep" and isinstance(value, dict):
        text = f'{value.get("pattern", "")} in {value.get("path", "")}'
    else:
        text = str(value)
    return {"kind": kind, "text": text}


def home(settings) -> dict:
    board = _board(settings)
    snap = _snapshot(settings)
    directives = _directives(settings)

    focus = None
    if board is not None and board.focus:
        try:
            fp = board.project(board.focus)
        except KeyError:
            fp = None
        if fp is not None:
            frepos = {f.lower() for f in fp.folders()}
            focus = {
                "name": fp.name, "next": fp.next, "waiting": list(fp.waiting),
                "queue": [{"status": d.explicit_status, "repo": d.repo,
                           "file": getattr(d, "queue_name", "") or d.path.name,
                           "title": d.title}
                          for d in directives if d.repo.lower() in frepos
                          and d.explicit_status in _QUEUE_STATUSES],
            }

    open_prs = _open_prs(settings)
    attention = [{"sev": sev, "who": _NOTE_WHO, "text": text} for sev, text in snap["notes"]]
    for row in snap["rows"]:
        for sev, text in _flags(row):
            if sev in ("crit", "warn"):
                attention.append({"sev": sev, "who": str(row.get("name") or ""), "text": text})
    for pr in open_prs:                            # a mass-deletion PR outranks everything else
        if pr.get("deletion_note"):
            label = f'{pr.get("project") or pr.get("repo") or "?"}#{pr.get("number") or "?"}'
            attention.append({"sev": "crit", "who": str(pr.get("project") or pr.get("repo") or ""),
                              "text": f'PR {label}: {pr["deletion_note"]}'})
    attention.sort(key=lambda a: 0 if a["sev"] == "crit" else 1)

    waiting = []
    for label, text, _project in snap["proposals"]:
        if "parked or active" in text:
            actions = [f"tier {label} parked", f"tier {label} active"]
        else:
            actions = [f"yes {label}", f"no {label}"]
        waiting.append({"kind": "proposal", "label": label, "text": text, "actions": actions})
    for d in _decisions(settings, directives):
        text = f"{d.title} ({d.repo} / {d.file})"
        if d.status == "Blocked":
            waiting.append({"kind": "blocked", "label": str(d.n), "text": text,
                            "actions": [f"retry {d.n}", f"drop {d.n}"]})
        elif d.status == "Queued" and not d.waiting_on:
            waiting.append({"kind": "queued", "label": str(d.n), "text": text,
                            "actions": [f"approve {d.n}"]})
        elif d.waiting_on:
            waiting.append({"kind": "gated", "label": "",
                            "text": f"{text} - waiting on {', '.join(d.waiting_on)}",
                            "actions": []})
        else:
            waiting.append({"kind": "review", "label": "", "text": text, "actions": []})
    for pr in open_prs:
        label = f'{pr.get("project") or pr.get("repo") or "?"}#{pr.get("number") or "?"}'
        text = f'PR {label}: {pr.get("title") or ""}' + (" (draft)" if pr.get("draft") else "")
        waiting.append({"kind": "pr", "label": label, "url": pr["url"], "text": text, "actions": []})
    if board is not None:
        for p in board.projects():
            for w in p.waiting:
                waiting.append({"kind": "todo", "label": "", "text": f"{p.name}: {w}", "actions": []})
        for w in board.setting("housekeeping") or []:
            waiting.append({"kind": "todo", "label": "", "text": f"Housekeeping: {w}", "actions": []})
        seen = set()
        for p in board.projects():
            for folder in sorted(p.folders() - seen):
                seen.add(folder)
                rm = roadmap.load(Path(settings.workspace) / folder)
                if rm is not None and rm.status == "draft":
                    waiting.append({"kind": "roadmap", "label": "",
                                    "text": f"roadmap awaiting approval: {folder}",
                                    "actions": [f"approve roadmap {folder}"]})

    counts = {}
    for p in board.projects() if board is not None else []:
        counts[p.tier] = counts.get(p.tier, 0) + 1
    tiers = [{"tier": t, "label": render.TIER_LABEL.get(t, t), "count": counts[t]}
             for t in render.TIER_ORDER if counts.get(t)]
    tiers += [{"tier": t, "label": t, "count": n}
              for t, n in sorted(counts.items()) if t not in render.TIER_ORDER]

    return {"generated_at": snap["generated_at"], "focus": focus, "attention": attention,
            "waiting": waiting, "tiers": tiers, "budget": budget(settings)["agents"]}


def dashboard(settings, tier: str = "", q: str = "") -> dict:
    """The / dashboard: one aggregate dict, every panel's page data keyed by name.
    ``tier``/``q`` are accepted for symmetry with the page call - the projects panel
    does the filtering itself."""
    return {"home": home(settings), "projects": projects(settings),
            "queue": queue(settings), "chat": chat(settings),
            "brief": brief(settings), "sessions": sessions(settings)}


def projects(settings) -> dict:
    board = _board(settings)
    rows = {r.get("name"): r for r in _snapshot(settings)["rows"]}
    by_tier = {}
    seen = set()
    for p in board.projects() if board is not None else []:
        # A name repeated in the board file (e.g. an auto-added untriaged row left
        # behind when the project was registered) shows once - the first entry wins.
        if p.name.lower() in seen:
            continue
        seen.add(p.name.lower())
        row = rows.get(p.name) or {}
        by_tier.setdefault(p.tier, []).append({
            "name": p.name, "what": p.what, "next": p.next, "waiting_count": len(p.waiting),
            "repo": p.repo or "", "local": bool(p.path),
            "days": row.get("days"), "flags": _flags(row),
            "children": [c for c in row.get("children") or [] if isinstance(c, dict)]})
    for projs in by_tier.values():
        projs.sort(key=_attention)
    tiers = [{"tier": t, "label": render.TIER_LABEL.get(t, t), "projects": by_tier[t]}
             for t in render.TIER_ORDER if t in by_tier]
    tiers += [{"tier": t, "label": t, "projects": ps}
              for t, ps in sorted(by_tier.items()) if t not in render.TIER_ORDER]
    return {"tiers": tiers}


def project(settings, name: str) -> dict | None:
    board = _board(settings)
    if board is None:
        return None
    try:
        p = board.project(name)
    except KeyError:
        return None
    snap = _snapshot(settings)
    row = next((r for r in snap["rows"] if r.get("name") == name), {})

    folders = sorted(p.folders())
    commits = []
    for folder in folders:
        path = Path(settings.workspace) / folder
        if not path.is_dir():
            continue
        for sha, date, subject in _log_lines(
                _git(path, "log", "-10", "--format=%h%x09%ad%x09%s", "--date=short")):
            commits.append({"repo": folder, "sha": sha, "date": date, "subject": subject})

    frepos = {f.lower() for f in folders}
    order = {status: i for i, (status, _) in enumerate(render.QUEUE_GROUPS)}
    dirs = sorted((d for d in _directives(settings) if d.repo.lower() in frepos),
                  key=lambda d: (order.get(d.explicit_status, len(order)),
                                 getattr(d, "queue_name", "") or d.path.name))
    directives = [{"repo": d.repo, "file": getattr(d, "queue_name", "") or d.path.name,
                   "title": d.title,
                   "status": d.explicit_status or "", "branch": d.branch or "",
                   "log": list(d.queue_log)} for d in dirs]

    history = [{"sha": sha, "date": date, "subject": subject}
               for sha, date, subject in _log_lines(
                   _git(board.path.parent, "log", "-10", "--format=%h%x09%ad%x09%s",
                        "--date=short", "--", board.path.name))
               if name.lower() in subject.lower()]

    roadmaps = []
    for folder in folders:
        rm = roadmap.load(Path(settings.workspace) / folder)
        if rm is None:
            roadmaps.append({"repo": folder, "status": None})
            continue
        roadmaps.append({
            "repo": folder, "status": rm.status, "approved": rm.approved,
            "errors": list(rm.errors), "stale": roadmap.stale(rm, _date.today()),
            "milestones": [{
                "id": m.id, "title": m.title, "status": m.status,
                "exit": [_exit_check(e) for e in m.exit],
                "steps": [{"id": s.id, "title": s.title, "kind": s.kind, "status": s.status,
                           "directive": s.directive, "detail": s.detail,
                           "size": s.size, "value": s.value, "needs": list(s.needs)}
                          for s in m.steps],
            } for m in rm.milestones],
        })

    return {
        "name": p.name, "tier": p.tier, "what": p.what, "next": p.next,
        "waiting": list(p.waiting), "repos": folders, "focused": board.focus == name,
        "days": row.get("days"), "flags": _flags(row),
        "children": [c for c in row.get("children") or [] if isinstance(c, dict)],
        "commits": commits, "directives": directives, "board_history": history,
        "roadmaps": roadmaps,
        "proposals": [{"label": label, "text": text}
                      for label, text, proj in snap["proposals"] if proj == name],
    }


def queue(settings) -> dict:
    directives = _directives(settings)
    numbers = {(d.repo, d.file): str(d.n) for d in _decisions(settings, directives)}
    groups = []
    for status, label in render.QUEUE_GROUPS:
        items = [_queue_item(d, numbers) for d in directives if d.explicit_status == status]
        groups.append({"status": status, "label": label, "items": items})
    return {"groups": groups}


def directive(settings, repo: str, file: str) -> dict | None:
    if repo in settings.protected:
        return None
    for d in scanner.scan_workspace(Path(settings.workspace)):
        qname = getattr(d, "queue_name", "") or d.path.name
        if d.repo != repo or qname != file:
            continue
        try:
            text = d.path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        return {"repo": d.repo, "file": qname, "title": d.title,
                "status": d.explicit_status or "", "text": text,
                "log_tail": _log_tail(repo, file)}
    return None


def _log_tail(repo: str, file: str) -> str | None:
    """The tail of the directive's last dispatch log, when the queue recorded one."""
    record = runner.last_runs().get((repo.lower(), file.lower()))
    if not record:
        return None
    try:
        return Path(record["log"]).read_text(encoding="utf-8", errors="replace")[-3000:]
    except (OSError, KeyError, TypeError):
        return None


#: A live-pid run whose log has not been touched this long is a recycled pid, not a
#: live run — the same judgement agentflow_budget.devin.RUNNING_STALE_AFTER makes
#: for billing minutes. The watchdog reaches for the log's mtime because Windows
#: reuses pids freely and pid_alive cannot tell a Realtek service from a dispatch.
RUN_STALE_LOG_S = 60 * 60


def _started_at(record: dict) -> datetime | None:
    """`started` is naive local time: attach the local zone with .astimezone()."""
    try:
        return datetime.fromisoformat(str(record["started"])).astimezone()
    except (KeyError, TypeError, ValueError):
        return None


def _log_age_s(log, now: datetime) -> float | None:
    """Seconds since the run's own dispatch log was last written — the field
    get_directive_status surfaces as log_age_s."""
    if not log:
        return None
    try:
        return max(0.0, now.timestamp() - Path(str(log)).stat().st_mtime)
    except OSError:
        return None


def _worktree(settings, repo: str, branch: str | None) -> str:
    """The dispatch worktree path — the same derivation as agentflow_loop.detect._workdir."""
    if not branch:
        return ""
    return str(Path(settings.workspace) / ".worktrees" / f"{repo}--{branch.split('/', 1)[-1]}")


def _run_row(record: dict, directive, settings, now: datetime, pid_alive) -> dict:
    """One runs.jsonl record as a page row. The state names the watchdog's verdicts:
    alive (pid is a live process), stale (pid alive but the log went quiet - a recycled
    pid), exited (pid gone and the directive moved on), exited without status (pid gone,
    still In progress - the ambiguous death the watchdog flags)."""
    try:
        alive = bool(pid_alive(int(record.get("pid"))))
    except (TypeError, ValueError):
        alive = False                       # a malformed run record reads as a dead run
    start = _started_at(record)
    elapsed = int((now - start).total_seconds()) if start is not None else None
    log = str(record.get("log") or "")
    log_age = _log_age_s(log, now)
    status = directive.explicit_status if directive is not None else None
    branch = directive.branch if directive is not None else None
    if alive and (log_age is None or log_age <= RUN_STALE_LOG_S):
        state = "alive"
    elif alive:
        state = "stale"
    elif status == "In progress":
        state = "exited without status"
    else:
        state = "exited"
    worktree = _worktree(settings, str(record.get("repo") or ""), branch)
    return {"repo": str(record.get("repo") or ""), "file": str(record.get("file") or ""),
            "title": directive.title if directive is not None else "",
            "status": status or "", "branch": branch or "",
            "agent": str(record.get("agent") or ""), "pid": str(record.get("pid") or ""),
            "started": str(record.get("started") or ""), "elapsed_s": elapsed,
            "log_age_s": log_age, "log": log, "worktree": worktree,
            "worktree_exists": bool(worktree) and Path(worktree).is_dir(), "state": state}


def runs(settings, now: datetime | None = None, pid_alive=None, last_runs=None) -> dict:
    """The /runs page: the latest run record per directive, newest first.

    Reads only - runner.last_runs() is the watchdog's own reader (a missing runs.jsonl
    is {}, malformed lines are skipped) and pid_alive defaults to the same probe the
    watchdog uses; neither is re-derived here."""
    now = now or datetime.now().astimezone()
    if now.tzinfo is None:
        now = now.astimezone()
    last_runs = last_runs or runner.last_runs
    pid_alive = pid_alive or runner.pid_alive
    try:
        records = last_runs()
    except (OSError, ValueError):
        records = {}
    directives = {(d.repo.lower(),
                   (getattr(d, "queue_name", "") or d.path.name).lower()): d
                  for d in _directives(settings)}
    rows = []
    for record in records.values():
        repo = str(record.get("repo") or "")
        if repo in settings.protected:
            continue
        key = (repo.lower(), str(record.get("file") or "").lower())
        rows.append(_run_row(record, directives.get(key), settings, now, pid_alive))
    rows.sort(key=lambda r: r["started"], reverse=True)
    return {"runs": rows}


def run(settings, repo: str, file: str, now: datetime | None = None, pid_alive=None) -> dict | None:
    """One run's detail for /run/<repo>/<file>: the same row plus the log tail."""
    if repo in settings.protected:
        return None
    record = runner.last_runs().get((repo.lower(), file.lower()))
    if not record:
        return None
    directive = next((d for d in _directives(settings)
                      if d.repo.lower() == repo.lower()
                      and (getattr(d, "queue_name", "") or d.path.name).lower() == file.lower()),
                     None)
    now = now or datetime.now().astimezone()
    if now.tzinfo is None:
        now = now.astimezone()
    row = _run_row(record, directive, settings, now, pid_alive or runner.pid_alive)
    row["log_tail"] = _log_tail(repo, file)
    return row


def brief(settings) -> dict:
    try:
        lines = Path(settings.brief_file).read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError):
        lines = []
    kept = [line for line in lines if line.strip()]
    return {"lines": kept[-200:][::-1]}


def work(settings, read_remote=None) -> dict:
    reader = read_remote or summary.read_remote
    remotes = []
    for spec in settings.board_remotes:
        data, err = reader(spec)
        remotes.append({"label": spec.get("label", spec.get("repo", "remote")),
                        "summary": data, "error": err})
    return {"remotes": remotes}


def collective(settings, now: datetime | None = None, seams: dict | None = None) -> dict:
    """The /collective page: this install's last published status document plus each
    peer's, from the peers.json cache (agentflow_loop.peers does the gh reads)."""
    from agentflow_loop import peers
    now = now or datetime.now().astimezone()
    conf = getattr(settings, "collective", None) or {}
    self_doc = None
    try:
        raw = json.loads((Path(settings.state_dir) / "collective.json").read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("doc"), dict):
            self_doc = raw["doc"]
    except (OSError, ValueError):
        pass
    try:
        entries = peers.cached(settings, now, seams)
    except Exception:
        entries = [{"install": str(s.get("install") or s.get("repo") or "?"), "doc": None,
                    "error": "status read failed", "fetched_at": now.isoformat()}
                   for s in conf.get("peers") or [] if isinstance(s, dict)]
    try:
        stale = float(conf.get("stale_minutes") or peers.DEFAULT_STALE_MINUTES)
    except (TypeError, ValueError):
        stale = peers.DEFAULT_STALE_MINUTES
    return {"self": self_doc, "peers": entries, "now": now.isoformat(), "stale_minutes": stale}


def _probe(url: str) -> bool:
    """Is a pane's http(s) surface answering? A 1.5s GET: any 2xx/3xx counts as up -
    a ttyd with no client still answers its index page. Any failure is down."""
    try:
        with urllib.request.urlopen(url, timeout=1.5) as r:
            return r.status < 400
    except urllib.error.HTTPError as exc:      # a redirect the handler won't follow still means up
        return exc.code < 400
    except Exception:
        return False


def sessions(settings) -> list[dict]:
    """The /sessions page: one card per configured [[web.pane]]. A portal-internal url
    ("/chat") is a lane, not a probe target - up stays None and the badge says "lane"."""
    out = []
    for p in getattr(settings.web, "panes", ()):
        up = None if p.url.startswith("/") else _probe(p.url)
        out.append({"name": p.name, "agent": p.agent, "kind": p.kind, "url": p.url, "up": up})
    return out


def chat(settings) -> dict:
    messages = []
    try:
        lines = (Path(settings.state_dir) / "web-chat.jsonl").read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError):
        lines = []
    for line in lines:
        try:
            m = json.loads(line)
        except ValueError:
            continue
        if not isinstance(m, dict):
            continue
        messages.append({"ts": str(m.get("ts", "")), "who": str(m.get("who", "")),
                         "text": str(m.get("text", ""))})
    busy = Sessions(Path(settings.state_dir) / "chat-sessions.json").busy("web:local:", 900)
    return {"messages": messages, "busy": busy}


def budget(settings) -> dict:
    """The budget picture the tick last wrote. Read only: a page never scans transcripts."""
    try:
        data = json.loads((Path(settings.state_dir) / "budget-status.json").read_text(encoding="utf-8"))
        out = {"generated_at": str(data.get("generated_at", "")), "agents": list(data.get("agents", []))}
        if isinstance(data.get("rollup"), dict):     # agent totals: self / incl. children, remaining
            out["rollup"] = data["rollup"]
        return out
    except (OSError, ValueError, AttributeError):
        return {"generated_at": "", "agents": []}
