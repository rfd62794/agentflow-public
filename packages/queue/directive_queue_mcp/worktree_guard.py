"""
Skeleton and unregistered worktree detection and cleanup.

When a worktree is cleaned up but the directory shell remains (no .git file
or not registered in git's worktree list), a re-dispatch should move it aside
and create a fresh worktree, never reuse the skeleton.
"""

from __future__ import annotations

import shutil
from datetime import datetime
from pathlib import Path

from directive_queue_mcp.store import git


def is_registered_worktree(repo_root: Path, workdir_path: Path) -> bool:
    """Check if a directory is a valid registered git worktree.

    A valid worktree must:
    1. Have a .git file (not a directory)
    2. Be listed in `git worktree list --porcelain`

    Returns True only if both conditions are met.
    """
    if not (workdir_path / ".git").exists():
        return False

    try:
        result = git(repo_root, "worktree", "list", "--porcelain")
        if result.returncode != 0:
            return False

        # Normalize paths for case-insensitive comparison on Windows
        workdir_normalized = workdir_path.resolve().as_posix().lower()

        # git worktree list --porcelain output has one "worktree <path>" line per worktree,
        # followed by "HEAD <sha>" and "branch <ref>". We need to match the lines that
        # start with "worktree ".
        for line in result.stdout.splitlines():
            if not line.startswith("worktree "):
                continue
            # Extract the path from "worktree <path>"
            listed_path_str = line[len("worktree "):].strip()
            if not listed_path_str:
                continue
            listed_path = Path(listed_path_str).resolve().as_posix().lower()
            if listed_path == workdir_normalized:
                return True
    except Exception:
        return False

    return False


def worktree_holding_branch(repo_root: Path, branch: str) -> Path | None:
    """The worktree `branch` is checked out in, or None when no worktree holds it.

    `git worktree add` refuses to check a branch out twice - and the `-f` the
    orphan path below uses overrides that refusal, silently making a second
    checkout of the same branch. A dispatch whose branch a hand-created worktree
    already carries must name the occupant rather than die on the collision
    (2026-10-06) or force past it. Porcelain pairs each `worktree <path>` line
    with a `branch refs/heads/<name>` line; a detached worktree has no branch
    line and never matches.
    """
    try:
        result = git(repo_root, "worktree", "list", "--porcelain")
        if result.returncode != 0:
            return None
        want = f"branch refs/heads/{branch}"
        current: Path | None = None
        for line in result.stdout.splitlines():
            if line.startswith("worktree "):
                current = Path(line[len("worktree "):].strip())
            elif line == want:
                return current
    except Exception:
        return None
    return None


def replace_orphan_skeleton(repo_root: Path, path: Path, orphans_root: Path,
                            _move_orphan_func=None) -> bool:
    """Move `path` aside when it is a directory that looks like a worktree but
    is not a valid registered one (no `.git` file, or missing from `git
    worktree list`), so the caller can create a fresh worktree there.

    Returns True when it moved something aside; False when `path` is not a
    directory (nothing to move) or is already a valid registered worktree
    (nothing to do).
    """
    if not path.is_dir() or is_registered_worktree(repo_root, path):
        return False
    move_orphan_to_trash(path, orphans_root, _move_orphan_func)
    return True


def move_orphan_to_trash(workdir_path: Path, orphans_root: Path, _rename_func=None) -> None:
    """Move a directory to the orphans folder with a timestamp.

    The _rename_func parameter is a seam for testing: it can be monkeypatched to
    fake the rename operation.
    """
    orphans_root.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    orphan_name = f"{workdir_path.name}-{timestamp}"
    orphan_path = orphans_root / orphan_name

    if _rename_func is not None:
        _rename_func(workdir_path, orphan_path)
    else:
        shutil.move(str(workdir_path), str(orphan_path))
