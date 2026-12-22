"""A daily, opt-in audit pass: one headless review per board-active repo, capped.

The board already tiers every repo and the tick already runs a daily board pass; what was
missing is the proactive half - look at an `active` repo and propose a directive for what
it finds. This pass does that slowly and fairly: at most `repos_per_day` repos a day,
least-recently-audited first, protected repos never, one summary notification per pass.

It never queues, approves or dispatches anything. What a repo's review proposes lands as a
Draft directive in that repo's `docs/directives/` and waits for the normal human flow.

State, both in `state_dir`, independent of the board's own markers:

    audit-day.txt    the once-a-day gate (same shape as board-day.txt, its own file so a
                     board-only install does not silently start auditing)
    audit-seen.json  {"<repo>": "<iso last-audited>"} - drives the rotation; updated for a
                     repo whether its review proposed something, found nothing, or failed
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from datetime import datetime
from pathlib import Path

from agentflow_board.model import Board

from agentflow_loop import board, messages, plugins, tick_watchdog
from agentflow_loop.messages import Message

SEEN_FILE = "audit-seen.json"
_MARKER = "audit-day.txt"


def _log(settings, line: str) -> None:
    from agentflow_loop import tick      # late: tick imports this module at the top
    tick._log(settings, line)


def _cfg(settings):
    return getattr(settings, "audit", None)


def enabled(settings) -> bool:
    """On only when the install opted in AND the board it reads tiers from is configured."""
    cfg = _cfg(settings)
    return bool(getattr(cfg, "enabled", False)) and board.enabled(settings)


def _marker(settings) -> Path:
    return settings.state_dir / _MARKER


def due(settings, now: datetime) -> bool:
    """The daily pass runs on the first tick at or after [audit] daily_at, once a day."""
    if not enabled(settings) or now.strftime("%H:%M") < str(getattr(_cfg(settings), "daily_at", "08:00")):
        return False
    try:
        return _marker(settings).read_text(encoding="utf-8").strip() != now.strftime("%Y-%m-%d")
    except OSError:
        return True


def mark_done(settings, now: datetime) -> None:
    _marker(settings).parent.mkdir(parents=True, exist_ok=True)
    _marker(settings).write_text(now.strftime("%Y-%m-%d"), encoding="utf-8")


def _load_seen(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        return {}
    return {str(repo): str(day) for repo, day in data.items()}


def _save_seen(path: Path, seen: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(seen, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, path)


def _protected(settings, seams: dict) -> frozenset:
    """Never audited, whatever the board says - the same rule dispatch follows."""
    names = frozenset(seams.get("protected") or ()) | frozenset(getattr(settings, "protected", ()))
    try:
        # Imported here, not at module top: the queue package reads its config from the
        # environment at import time, and cli._export_for_queue sets it first.
        from directive_queue_mcp import config as queue_config
        names |= frozenset(queue_config.PROTECTED_REPOS)
    except Exception:
        pass
    return names


def _active_repos(board_obj, protected: frozenset) -> list[str]:
    """Repo folder names covered by `active` projects, protected ones hard-excluded."""
    repos: list[str] = []
    for project in board_obj.projects():
        if project.tier != "active":
            continue
        for folder in sorted(project.folders()):
            if folder not in protected and folder not in repos:
                repos.append(folder)
    return repos


def _skipped(reason: str) -> dict:
    return {"skipped": reason, "audited": [], "proposed": {}, "notified": False}


def run(settings, deps, now: datetime, *, seams=None, deadline=None,
        clock=time.monotonic) -> dict:
    """One audit pass: pick up to `repos_per_day` active repos, review each headless.

    `seams` is the test injection point: board_load, protected, run_headless and notify
    may each be replaced; anything absent falls back to the real path (`deps.run_headless`
    for the model call, the install's notifier for the message).
    """
    seams = dict(seams or {})
    cfg = _cfg(settings)
    if not getattr(cfg, "enabled", False):
        return _skipped("audit disabled")
    if not board.enabled(settings):
        return _skipped("board disabled")
    if not due(settings, now):
        return _skipped("not due")

    load_board = seams.get("board_load") or Board.load
    run_headless = seams.get("run_headless") or getattr(deps, "run_headless", None)
    notify = seams.get("notify")
    if run_headless is None:
        return _skipped("no headless runner")

    seen_path = settings.state_dir / SEEN_FILE
    seen = _load_seen(seen_path)
    before = dict(seen)
    try:
        eligible = _active_repos(load_board(Path(settings.board_file)), _protected(settings, seams))
    except Exception as exc:
        _log(settings, f"audit: board unreadable: {exc}")
        return _skipped(f"board unreadable: {exc}")

    # Least-recently-audited first; a repo never audited ("") sorts before every timestamp.
    eligible.sort(key=lambda repo: seen.get(repo, ""))
    cap = max(0, int(getattr(cfg, "repos_per_day", 2)))
    # A deferred pass stamps the repos it did audit as seen today, and its rerun
    # (the marker stays open) must not audit a further `cap` on the same day:
    # count what today already holds across reruns and stop at the cap.
    today = now.strftime("%Y-%m-%d")
    done_today = sum(1 for repo in eligible if str(seen.get(repo, "")).startswith(today))
    selected = eligible[:max(0, cap - done_today)]

    audited: list[str] = []
    proposed: dict[str, str] = {}
    errors: list[str] = []
    deferred: list[str] = []
    for repo in selected:
        # The tick's bound (`deadline`, a clock() value): a repo not reached keeps
        # its place - it is not stamped seen, so the next pass picks it first.
        if deadline is not None and clock() >= deadline:
            deferred.append(repo)
            continue
        tick_watchdog.note_step(f"audit {repo}")
        trig = {"kind": "audit", "repo": repo,
                "workdir": str(Path(settings.workspace) / repo),
                "model": str(getattr(cfg, "model", "sonnet"))}
        try:
            result, _raw = run_headless(trig)
            change = (result or {}).get("status_change")
            if change:
                note = change.get("note") if isinstance(change, dict) else str(change)
                proposed[repo] = note or (result or {}).get("summary", "")
        except Exception as exc:
            # One failed repo must not stop the rest - the same shape pulse uses per level.
            errors.append(repo)
            _log(settings, f"audit: {repo} review failed: {exc}")
        # Recorded either way: a repo whose review keeps failing (or keeps finding nothing)
        # must not eat the cap every day while the rest of the board waits.
        seen[repo] = now.isoformat()
        audited.append(repo)

    if seen != before:
        _save_seen(seen_path, seen)

    notified = False
    if proposed:
        lines = [f"{repo}: {note}" for repo, note in proposed.items()]
        msg = Message(sender=messages.sender_of(settings), category="fyi",
                      what=f"audit: {len(audited)} repo(s) checked, "
                           f"{len(proposed)} draft directive(s) proposed",
                      affects="\n".join(lines),
                      reply="they sit Queued in the queue - approve the ones worth running")
        try:
            if notify is None:
                notifier = plugins.build_notifier(settings)
                notify = notifier.notify
            notified = messages.deliver(notify, msg) == "sent"
        except Exception as exc:
            _log(settings, f"audit: notify failed: {exc}")

    summary = {"audited": audited, "proposed": proposed, "notified": notified}
    if deferred:
        summary["deferred"] = deferred
    if errors:
        summary["errors"] = errors
    _log(settings, f"audit {json.dumps(summary)}")
    return summary
