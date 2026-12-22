"""The two edits agents make to a board on their own. Everything else is a proposal."""

from __future__ import annotations

from pathlib import Path

from agentflow_board.model import Board
from agentflow_board.scan import ScanResult


def apply(board: Board, result: ScanResult) -> list[str]:
    changes: list[str] = []
    projects = board.projects()
    names = {p.name for p in projects}
    by_folder = {}
    for p in projects:
        for folder in p.folders():
            by_folder.setdefault(folder.lower(), p)

    for folder in result.stray_repos:
        match = by_folder.get(folder.name.lower())
        if match is not None and not match.path:
            board.set_path(match.name, folder.as_posix())
            changes.append(f"{match.name}: local folder found again")
            continue
        if folder.name in names:
            changes.append(f"skipped {folder.name}: a project with that name already exists")
            continue
        board.add_project(folder.name, path=folder.as_posix())
        names.add(folder.name)
        changes.append(f"add {folder.name} (untriaged, local folder)")

    for remote in result.remote_unlisted:
        name = remote.name_with_owner.split("/")[-1]
        match = by_folder.get(name.lower())
        if match is not None or name in names:
            continue          # already on the board under a folder name; nothing to add
        board.add_project(name, repo=remote.name_with_owner)
        names.add(name)
        changes.append(f"add {name} (untriaged, {remote.name_with_owner})")

    for row in result.rows:
        p = row.project
        # Only a folder that is truly gone loses its path; one that exists but is not a git
        # repo keeps it (scan.check reports both as exists=False).
        if p.path and not Path(p.path).exists():
            board.drop_path(p.name)
            changes.append(f"{p.name}: local folder gone, now remote only")
    return changes
