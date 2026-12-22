"""The queue's ownership marker for the worktrees it provisions.

create_worktree writes ``agentflow-owner.json`` into the new tree's git admin
dir (``<repo>/.git/worktrees/<name>/``). The done_worktrees janitor reaps a
``<repo>--<slug>`` folder only when it can prove the queue made it: this
marker naming that very path, or the tree checked out on the row's own
branch. The marker lives in the admin dir, not the tree, so it never shows in
``git status``; a tree whose registration vanished loses it too, and is then
never reaped (the 2026-12-14 ExampleMCP loss).
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

OWNER_MARKER = "agentflow-owner.json"


def admin_dir_of(worktree_path: Path) -> Path | None:
    """The git admin dir a linked worktree's `.git` FILE points at, or None
    (no `.git` file, unreadable, or not a `gitdir:` pointer)."""
    try:
        text = (Path(worktree_path) / ".git").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("gitdir:"):
            raw = line.split(":", 1)[1].strip()
            if not raw:
                return None
            p = Path(raw)
            return p if p.is_absolute() else (Path(worktree_path) / p)
    return None


def _norm_path(p) -> str:
    try:
        return os.path.normcase(os.path.realpath(os.fspath(p)))
    except (OSError, TypeError, ValueError):
        return ""


def mark_owned(worktree_path: Path, branch: str) -> bool:
    """Record that the queue provisioned `worktree_path` on `branch`. Best
    effort - a failed write only means the janitor falls back to its branch
    proof (or keeps the tree); it never fails a dispatch."""
    admin = admin_dir_of(worktree_path)
    if admin is None or not admin.is_dir():
        return False
    try:
        (admin / OWNER_MARKER).write_text(json.dumps({
            "owner": "agentflow-queue", "path": str(worktree_path), "branch": branch,
            "created": datetime.now(timezone.utc).isoformat(timespec="seconds")}),
            encoding="utf-8")
        return True
    except OSError:
        return False


def owned_by_queue(worktree_path: Path, admin: Path | None = None) -> bool:
    """True only when the admin dir holds a readable OWNER_MARKER that names
    this very path. Anything unreadable or mismatched answers False."""
    admin = admin if admin is not None else admin_dir_of(worktree_path)
    if admin is None:
        return False
    try:
        data = json.loads((Path(admin) / OWNER_MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict) or data.get("owner") != "agentflow-queue":
        return False
    want = _norm_path(worktree_path)
    return bool(want) and _norm_path(data.get("path") or "") == want
