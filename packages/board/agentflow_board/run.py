"""One board pass: scan, apply the facts, find proposals, render the page, share the summary."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from agentflow_board import facts, focus as focus_mod, model, proposals, prs, render, scan, summary


@dataclass
class Options:
    out_dir: Path
    state_dir: Path
    fetch: bool = False
    offline: bool = False
    title: str = "Portfolio status"
    install: str = ""
    queue_groups: dict = field(default_factory=dict)       # render.QUEUE_GROUPS status -> [row dict]
    extra_notes: list = field(default_factory=list)        # [(severity, text)] from the caller
    remotes: list = field(default_factory=list)            # [{label, repo, ref, path, gh_user}]
    publish_repo: Path | None = None                       # where board-summary.json is committed
    publish_push: bool = True
    commit: bool = True                                    # commit agent edits to the board file
    list_repos: object = None                              # test seam for scan.github_repos
    read_remote: object = None                             # test seam for summary.read_remote
    publish: object = None                                 # test seam for summary.publish
    budget: list = field(default_factory=list)             # one line per agent, carried in the summary


def write_snapshot(state_dir: Path, rows, labelled, notes, now: datetime) -> Path:
    """What the list pages of `agentflow web` read, so no page scans every repo per request."""
    data = {
        "generated_at": now.strftime("%Y-%m-%d %H:%M"),
        "rows": [{"name": r.project.name, "days": r.health.days if r.health else None,
                  "flags": [list(f) for f in r.flags],
                  "children": [dict(c) for c in getattr(r, "children", None) or []]}
                 for r in rows],
        "proposals": [[label, p.text, p.project] for label, p in labelled],
        "notes": [list(n) for n in notes],
    }
    path = Path(state_dir) / "board-snapshot.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    os.replace(tmp, path)
    return path


def labelled_proposals(board, result, state_dir: Path, today: date):
    declined = proposals.load_declined(state_dir / "board-declined.json", today)
    return proposals.number(proposals.find(board, result, declined=declined),
                            state_dir / "board-proposals.json")


def _notes(board, result, extra=()) -> list:
    notes = list(extra)
    if not result.github_ok:
        notes.append(("info", "GitHub listing skipped (gh not logged in?)"))
    for folder in result.stray_folders:
        notes.append(("warn", f"new folder not on the board: {folder.as_posix()}"))
    active = sum(1 for p in board.projects() if p.tier == "active")
    limit = int(board.setting("wip_limit", 4) or 4)
    if active > limit:
        notes.append(("warn", f"{active} active projects - over the limit of {limit}; park one"))
    return notes


def snapshot(board_file: Path, state_dir: Path, *, now: datetime | None = None, list_repos=None) -> Path:
    """Refresh only board-snapshot.json: an offline scan, no board edits, no STATUS.md.

    The tick runs this every time so the local site is never more than one tick old, while
    the daily pass stays the only thing that edits the board or rewrites the tracked pages.
    """
    now = now or datetime.now()
    board = model.Board.load(board_file)
    kwargs = {"fetch": False, "offline": True}
    if list_repos is not None:
        kwargs["list_repos"] = list_repos
    result = scan.scan(board, **kwargs)
    labelled = labelled_proposals(board, result, state_dir, now.date())
    return write_snapshot(state_dir, result.rows, labelled, _notes(board, result), now)


def run(board_file: Path, opts: Options, *, now: datetime | None = None) -> dict:
    now = now or datetime.now()
    board = model.Board.load(board_file)
    kwargs = {"fetch": opts.fetch, "offline": opts.offline}
    if opts.list_repos is not None:
        kwargs["list_repos"] = opts.list_repos
    result = scan.scan(board, **kwargs)

    changes = facts.apply(board, result)
    if changes:
        board.save()
        if opts.commit:
            model.commit_edit(board.path, "board: " + "; ".join(changes)[:200])
        board = model.Board.load(board_file)
        result = scan.scan(board, **{**kwargs, "fetch": False})   # re-read rows after the edit

    labelled = labelled_proposals(board, result, opts.state_dir, now.date())

    notes = _notes(board, result, opts.extra_notes)
    active = sum(1 for p in board.projects() if p.tier == "active")
    limit = int(board.setting("wip_limit", 4) or 4)

    extras = render.Extras(title=opts.title, proposals=[(label, p.text) for label, p in labelled])
    if board.focus:
        try:
            fp = board.project(board.focus)
        except KeyError:
            fp = None
        if fp is not None:
            repos = {r.lower() for r in fp.folders()}
            extras.focus, extras.focus_next, extras.focus_waiting = fp.name, fp.next, list(fp.waiting)
            extras.focus_queue = [dict(q, status=status) for status, _ in render.QUEUE_GROUPS
                                  for q in opts.queue_groups.get(status, []) if q["repo"].lower() in repos]

    reader = opts.read_remote or summary.read_remote
    for spec in opts.remotes:
        data, err = reader(spec)
        extras.remotes.append({"label": spec.get("label", spec.get("repo", "remote")), "summary": data, "error": err})

    cfg = {"housekeeping": list(board.setting("housekeeping") or []), "wip_limit": limit}
    opts.out_dir.mkdir(parents=True, exist_ok=True)
    (opts.out_dir / "STATUS.md").write_text(
        render.render_md(cfg, result.rows, notes, now, opts.queue_groups, extras), encoding="utf-8")
    (opts.out_dir / "dashboard.html").write_text(
        render.render_html(cfg, result.rows, notes, now, opts.queue_groups, extras), encoding="utf-8")

    write_snapshot(opts.state_dir, result.rows, labelled, notes, now)
    if not opts.offline:
        try:
            prs.collect(board, opts.state_dir)    # the daily online pass refreshes the PR cache
        except Exception:
            pass                                  # gh must never break a board pass

    published = ""
    if opts.publish_repo is not None:
        data = summary.build(result.rows, install=opts.install, focus=board.focus, now=now)
        if opts.budget:
            data["budget"] = list(opts.budget)
        publisher = opts.publish or summary.publish
        published = publisher(Path(opts.publish_repo), data, push=opts.publish_push)

    waiting = sum(len(p.waiting) for p in board.projects()) + len(cfg["housekeeping"]) + len(labelled)
    return {
        "projects": len(result.rows), "active": active, "changes": changes,
        "proposals": [(label, p.text) for label, p in labelled], "waiting": waiting,
        "focus": board.focus, "published": published,
    }


def answer(board_file: Path, text: str, state_dir: Path, *, today: date | None = None,
           commit: bool = True) -> str | None:
    """Apply `yes P3` / `no P3` / `tier P3 parked`. None when `text` is not a board reply."""
    parsed = proposals.parse(text)
    if parsed is None:
        return None
    today = today or date.today()
    board = model.Board.load(board_file)
    result = scan.scan(board, offline=True)
    labelled = labelled_proposals(board, result, state_dir, today)
    verb, label, arg = parsed
    out = proposals.answer(board, labelled, verb, label, arg, state_dir / "board-declined.json", today)
    board.save()
    if commit:
        model.commit_edit(board.path, f"board: {text.strip()} ({out})"[:200])
    return out


def set_focus(board_file: Path, name: str | None, *, commit: bool = True) -> str:
    board = model.Board.load(board_file)
    msg = focus_mod.set_focus(board, name)
    board.save()
    if commit:
        model.commit_edit(board.path, f"board: {msg}"[:200])
    return msg


def focus_repos(board_file: Path, extra_names=()) -> set[str]:
    """The focused projects' repo folder names; empty when there is no focus or no board."""
    try:
        return focus_mod.focus_repos(model.Board.load(board_file), extra_names)
    except (OSError, ValueError):
        return set()
