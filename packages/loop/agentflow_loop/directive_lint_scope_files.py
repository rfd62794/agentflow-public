"""Which checkout a linted directive lives in, and the files inside it.

Lint checks that resolve a directive's scope against the file tree must walk
the directive's own checkout (live repo or worktree), never the whole
workspace: a bare `workspace_root.rglob("*")` crawls every repo, .venv,
node_modules and worktree and hangs `agentflow lint <file>` for minutes.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

_PRUNE = {".git", ".venv", "node_modules", ".worktrees", "__pycache__"}
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def checkout_root(path: Path, ctx) -> Path | None:
    """The nearest ancestor of `path` holding `docs/directives`, else
    `workspace_root/repo` when a repo is named, else None. Never a bare
    workspace root."""
    for parent in Path(path).resolve().parents:
        if (parent / "docs" / "directives").is_dir():
            return parent
    if getattr(ctx, "repo", ""):
        return Path(ctx.workspace_root) / ctx.repo
    return None


def scope_files(root: Path, *, untracked: bool = False) -> list[str]:
    """Posix paths of the files under `root`: `git ls-files` (tracked, plus
    unignored untracked when asked), falling back to a pruned walk."""
    root = Path(root)
    if not root.is_dir():
        return []
    args = ["git", "-C", str(root), "ls-files", "-z"]
    if untracked:
        args += ["--cached", "--others", "--exclude-standard"]
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=30,
                              check=True, creationflags=_NO_WINDOW)
        return [p for p in proc.stdout.split("\0") if p]
    except (subprocess.SubprocessError, OSError):
        return _walk(root)


def _walk(root: Path) -> list[str]:
    out: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _PRUNE]
        base = Path(dirpath)
        out.extend((base / f).relative_to(root).as_posix() for f in filenames)
    return out
