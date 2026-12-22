"""The loop's side of the project board: build the queue view, run the daily pass, read focus."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from agentflow_board import run as board_run
from agentflow_board.render import QUEUE_GROUPS


def queue_groups(directives) -> dict:
    """Queue items by status, in the shape the status page renders (ported from pulse.py)."""
    groups = {status: [] for status, _ in QUEUE_GROUPS}
    for d in directives:
        status = getattr(d, "explicit_status", None)
        if not getattr(d, "has_queue_block", False) or status not in groups:
            continue
        path = getattr(d, "path", None)
        groups[status].append({
            "repo": getattr(d, "repo", ""), "file": path.name if path is not None else "",
            "title": getattr(d, "title", "") or "", "assigned": getattr(d, "assigned_to", None) or "-",
            "branch": getattr(d, "branch", None) or "",
            "depends_on": list(getattr(d, "depends_on", ()) or ()),
        })
    return groups


def enabled(settings) -> bool:
    """True when a board file is configured and exists on disk."""
    return bool(getattr(settings, "board_file", None)) and Path(settings.board_file).is_file()


def options(settings, directives, *, fetch: bool, offline: bool = False) -> board_run.Options:
    """Build the board run options for this install from its settings and queue directives."""
    return board_run.Options(
        out_dir=Path(settings.board_out or Path(settings.board_file).parent), state_dir=settings.state_dir,
        fetch=fetch, offline=offline, title=settings.board_title, install=settings.name,
        queue_groups=queue_groups(directives), remotes=list(settings.board_remotes),
        publish_repo=settings.board_publish_repo, budget=budget_lines(settings),
    )


def budget_lines(settings) -> list[str]:
    """This install's budget, one line per agent, for the summary the other install reads."""
    if not getattr(settings, "budget", None):
        return []
    try:
        import json
        from agentflow_budget import report
        picture = json.loads((settings.state_dir / "budget-status.json").read_text(encoding="utf-8"))
        return [line for line in report.render_text(picture).splitlines() if line.strip()]
    except Exception:
        return []


def run(settings, directives, *, fetch: bool = False, offline: bool = False, now: datetime | None = None) -> dict:
    """Run the board pass over the configured board file and return its result dict."""
    return board_run.run(Path(settings.board_file), options(settings, directives, fetch=fetch, offline=offline), now=now)


def snapshot(settings, now: datetime | None = None) -> Path:
    """Take a snapshot of the board file, keeping it under the state directory, and return its path."""
    return board_run.snapshot(Path(settings.board_file), settings.state_dir, now=now)


def _marker(settings) -> Path:
    return settings.state_dir / "board-day.txt"


def due(settings, now: datetime) -> bool:
    """The daily pass runs on the first tick at or after [board] daily_at, once a day."""
    if not enabled(settings) or now.strftime("%H:%M") < settings.board_daily_at:
        return False
    try:
        return _marker(settings).read_text(encoding="utf-8").strip() != now.strftime("%Y-%m-%d")
    except OSError:
        return True


def mark_done(settings, now: datetime) -> None:
    """Record today's date in the marker file so the daily pass is not run again today."""
    _marker(settings).parent.mkdir(parents=True, exist_ok=True)
    _marker(settings).write_text(now.strftime("%Y-%m-%d"), encoding="utf-8")


def focus_repos(settings) -> set[str]:
    """Repos the board focus covers, plus any local extras from settings; empty when the board is disabled."""
    if not enabled(settings):
        return set()
    from agentflow_loop import focus_state
    board_obj = focus_state.load_board(settings)
    if board_obj is None:
        return set()
    extra = getattr(settings, "board_focus_local", ())
    return focus_state.family_repos(board_obj, extra)
