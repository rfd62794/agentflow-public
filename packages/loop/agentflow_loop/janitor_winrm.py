r"""Windows-safe recursive delete for the `done_worktrees` janitor kind.

`git worktree remove` on this install's boxes regularly fails "Directory not
empty" on trees carrying `.venv`/`node_modules` content - read-only files and
paths past MAX_PATH - while still unregistering the worktree (the 2026-10-10
disk-fill report). This helper is the follow-through: what git could not
delete, it deletes as a plain folder.

Three hardenings over a bare shutil.rmtree:

- ``onerror`` clears the read-only bit (``os.chmod``) and retries the failed
  call once per file - git pack files and pip-installed binaries land 0o444.
- The tree is addressed through the ``\\?\`` prefix on Windows, which bypasses
  the 260-char MAX_PATH check - a worktree's nested node_modules path blows
  past it easily.
- One whole-tree retry: a transient lock (an indexer, a dying child process)
  gets a second pass, then the OSError propagates so the caller records the
  folder as still present rather than claiming a reap that did not happen.

Junctions/symlinks inside the tree are unlinked, never descended - the caller
runs ``janitor._unlink_links`` first, and rmtree itself never follows a link
into its target either way.
"""

from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path


def _longpath(path: Path) -> str:
    """`\\\\?\\`-prefixed absolute spelling on Windows; the plain path elsewhere."""
    s = os.path.abspath(str(path))
    if os.name == "nt" and not s.startswith("\\\\?\\"):
        return "\\\\?\\" + s
    return s


def _onerror(func, p, _exc_info) -> None:
    """shutil.rmtree onerror: add the write bit and retry the one failed call.
    A second failure propagates - the whole-tree retry below is the bound."""
    os.chmod(p, os.stat(p).st_mode | stat.S_IWRITE)
    func(p)


def _rm_retry(func, p) -> None:
    """The _onerror repair inline for the gated walk: one call, then write
    bit on + one retry, then let the OSError propagate - the whole-tree
    retry in rmtree is still the outer bound."""
    try:
        func(p)
    except OSError:
        os.chmod(p, os.stat(p).st_mode | stat.S_IWRITE)
        func(p)


def _unlink_link(p) -> None:
    """Remove a junction/symlink dir entry itself, never its target -
    _unlink_links's rmdir-then-unlink pair."""
    try:
        os.rmdir(p)
    except OSError:
        os.unlink(p)


def _walk_delete(target: str, alive) -> None:
    """The gated tree delete - shutil.rmtree cannot be interrupted mid-walk,
    and an ungated delete of a ~90k-file worktree outlives the whole pass
    budget (Janitor_Pass_Respects_Budget). Files unlink per dir, link dirs
    are unlinked and pruned in place so the walk never descends into a live
    target (the caller's _unlink_links contract, made explicit), real dirs
    rmdir bottom-up. `alive` - the pass gate's poll, janitor_budget.alive_of
    - is consulted between dirs and every 256 files (the _dir_bytes rhythm);
    a spent gate returns with the residue still on disk and the caller's
    path.exists() check names a budget-cut delete, not a failed one. Raises
    the same OSErrors shutil.rmtree does (FileNotFound on a missing target
    included), so the whole-tree retry still applies."""
    from directive_queue_mcp.worktree import _is_link       # lazy: queue pkg
    if _is_link(Path(target)):
        _rm_retry(_unlink_link, target)
        return
    stack, seen, saw = [], 0, False
    for dirpath, dirnames, filenames in os.walk(target, topdown=True):
        saw = True
        if alive is not None and not alive():
            return                   # dead gate: residue stays, pass moves on
        stack.append(dirpath)
        keep = []
        for name in dirnames:
            p = Path(dirpath) / name
            if _is_link(p):
                try:
                    _unlink_link(p)
                except OSError:
                    pass             # locked link: pruned anyway, never walked
            else:
                keep.append(name)
        dirnames[:] = keep
        for name in filenames:
            seen += 1
            if alive is not None and not seen % 256 and not alive():
                return
            _rm_retry(os.unlink, os.path.join(dirpath, name))
    if not saw:
        os.rmdir(target)             # missing target: FileNotFoundError, as before
        return
    for dirpath in reversed(stack):
        if alive is not None and not alive():
            return
        _rm_retry(os.rmdir, dirpath)


def rmtree(path: Path, alive=None) -> None:
    """Delete `path` and everything under it, or raise the last OSError.

    Two attempts total: the first with per-file read-only repair, then one
    whole-tree retry for locks that clear between passes. Raises FileNotFound
    -style OSErrors like shutil.rmtree does; callers check `path.exists()`
    after the fact rather than parsing the exception.

    `alive` is the pass gate's poll (janitor_budget.alive_of): a spent gate
    ends the walk early and skips the retry, leaving residue on disk that the
    caller's path.exists() check names as budget-cut. None keeps the old
    unbounded shutil.rmtree contract for callers outside a gated pass.
    """
    target = _longpath(Path(path))
    if alive is not None:
        try:
            _walk_delete(target, alive)
        except OSError:
            if not alive():
                return           # spent: no retry - the residue is named above
            _walk_delete(target, alive)
        return
    try:
        shutil.rmtree(target, onerror=_onerror)
    except OSError:
        shutil.rmtree(target, onerror=_onerror)
