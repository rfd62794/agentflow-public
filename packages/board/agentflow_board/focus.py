"""The one-line nudge: which project the loop serves first."""

from __future__ import annotations

from agentflow_board.model import Board


def set_focus(board: Board, name: str | None) -> str:
    board.focus = name                      # KeyError for an unknown project
    if name is None:
        return "focus cleared"
    return f"focus: {name} (repos: {', '.join(sorted(board.project(name).folders())) or '-'})"


def focus_repos(board: Board, extra_names=()) -> set[str]:
    """Repos this install serves first: the shared focus plus this install's own projects."""
    if isinstance(extra_names, str):
        extra_names = (extra_names,)
    repos: set[str] = set()
    for name in (board.focus, *extra_names):
        if not name:
            continue
        try:
            repos |= board.project(name).folders()
        except KeyError:
            continue                    # an install-local name the shared file doesn't know
    return repos


def order(items, repo_of, repos: set[str]) -> list:
    """Focus-first, otherwise unchanged. Never drops or adds anything."""
    if not repos:
        return list(items)
    wanted = {r.lower() for r in repos}
    items = list(items)
    return ([i for i in items if (repo_of(i) or "").lower() in wanted]
            + [i for i in items if (repo_of(i) or "").lower() not in wanted])
