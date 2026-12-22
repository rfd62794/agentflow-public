"""Workspace folder shapes discovery refuses (split out of scanner.py): scratch
names (`is_scratch`, the install's `discovery_ignore` list) and linked git
worktrees (`_is_linked_worktree`). Pure filesystem/name logic, no git spawn."""

from __future__ import annotations

import os
from collections.abc import Iterable
from pathlib import Path, PureWindowsPath


# --------------------------------------------------------------- scratch dirs
#
# The 2026-10-10 workspace audit found the workspace holding 20 rfd-merge-*
# scratch clones, PrivyBot-backup, _PrivyBot-dup-review-*, verify-pr496,
# .backups and _backups beside the real repos, and discovery walked all of
# them. is_scratch names those shapes; discover_repos skips them.

# The harness's own scratch-named dirs at workspace root - skipped by
# discovery like the rest, but never reported as clutter: .worktrees holds
# every live dispatch worktree and .claude the workspace's own settings dir.
_INFRA_DIRS = frozenset({".worktrees", ".claude"})


def is_scratch(name: str, ignore: Iterable[str] = ()) -> bool:
    """True when a workspace folder name is scratch, not a real repo.

    Scratch shapes (case-insensitive): ``rfd-merge-*``, ``verify-*``, names
    ending ``-backup`` or carrying ``-backup-``, ``_*`` and ``.*`` prefixed
    dirs, plus an exact member of ``ignore`` (the install's
    ``[install] discovery_ignore`` list)."""
    lowered = name.lower()
    return (name in ignore
            or lowered.startswith(("rfd-merge-", "verify-", "_", "."))
            or lowered.endswith("-backup") or "-backup-" in lowered)


def _resolved_ignore(ignore: Iterable[str] | None) -> tuple[str, ...]:
    """An explicit list wins; None resolves ``[install] discovery_ignore`` per
    call so a config edit applies to the very next scan (same discipline as
    config.load_devin_rules)."""
    if ignore is not None:
        return tuple(ignore)
    try:
        from directive_queue_mcp import config as _config
        return tuple(_config.discovery_ignore())
    except Exception:                                                # noqa: BLE001
        return ()


def _is_linked_worktree(path: Path, workspace_root: Path | None = None) -> bool:
    """True when ``path/.git`` is a FILE pointing into a repo's ``worktrees/``
    admin dir (``gitdir: <main>/.git/worktrees/<name>``) - a linked worktree,
    whose directive copies duplicate the main checkout's rows. A ``.git`` dir,
    or a file pointing elsewhere (a submodule's ``.git/modules/...``), is not.

    With ``workspace_root`` the answer is "a duplicate worth skipping": the
    worktree's main checkout must itself sit directly inside the scanned
    workspace. A worktree whose main checkout lives elsewhere is the only copy
    this scan will see, so it is kept rather than silently dropped."""
    dot_git = path / ".git"
    try:
        if not dot_git.is_file():
            return False
        first = dot_git.read_text(encoding="utf-8", errors="replace").splitlines()[:1]
    except OSError:
        return False
    raw = first[0].partition(":")[2].strip() if first else ""
    target = raw.replace("\\", "/")
    if "/.git/worktrees/" not in target and "/worktrees/" not in target:
        return False
    if workspace_root is None:
        return True
    # A UNC target would make Windows open an SMB connection (NTLM leak) the
    # moment it is resolved or stat'ed: never touch it - treat the main checkout
    # as outside the workspace, so the repo is kept.
    if target.startswith("//") or PureWindowsPath(raw).drive.startswith("\\\\"):
        return False
    main = target.partition("/.git/worktrees/")[0] if "/.git/worktrees/" in target else ""
    if not main:
        return True
    # Lexical compare only (no resolve): the main checkout's parent must be the
    # scanned workspace; is_dir() is asked of the workspace's own child, never
    # of the path the .git file supplied.
    norm = lambda q: os.path.normcase(os.path.normpath(str(q)))   # noqa: E731
    main_p = Path(main)
    if norm(main_p.parent) != norm(workspace_root):
        return False
    try:
        return (workspace_root / main_p.name).is_dir()
    except OSError:
        return False
