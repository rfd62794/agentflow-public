"""Path helpers for the scratch gate (Review_Worktree_Reaper child 1): one
canonical spelling per path, and the fail-closed NEVER list. Pure - nothing
here deletes, moves or writes.

A path is compared only after ``realpath`` (8.3 short names expand to the long
name, junctions and symlinks resolve) with any Windows ``\\\\?\\`` extended
prefix stripped first, so the verbatim spelling of a live repo or the state dir
cannot slip past the NEVER list. A ``\\\\.\\`` device path is unprovable, so it
is never touched. Every failure here answers "never": an unproven lookup must
not become data loss.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path


class ReposUnavailable(Exception):
    """The ``repos`` seam is absent, raised, or listed nothing: the live
    checkouts are unknown, so the NEVER list cannot be trusted."""


def _strip_prefix(s: str) -> "str | None":
    """Drop a leading ``\\\\?\\`` (``\\\\?\\UNC\\x`` -> ``\\\\x``); None for ``\\\\.\\``."""
    if s.startswith("\\\\?\\UNC\\"):
        return "\\\\" + s[8:]
    if s.startswith("\\\\?\\"):
        return s[4:]
    return None if s.startswith("\\\\.\\") else s


def long_path(path) -> "Path | None":
    """The real, long-name spelling of `path` (case kept - names feed rules
    that compare case-sensitively); None when it cannot be proven."""
    try:
        s = _strip_prefix(os.fspath(path))
        return None if s is None else Path(os.path.realpath(s))
    except (OSError, RuntimeError, TypeError, ValueError):
        return None


def resolve_path(path) -> "Path | None":
    """`long_path`, case-folded: the comparison form for the NEVER list."""
    p = long_path(path)
    return None if p is None else Path(os.path.normcase(str(p)))


def entries(path) -> list:
    """All DirEntry rows of `path`; the scandir iterator is always closed."""
    with os.scandir(path) as it:
        return list(it)


def _open_error(path: str) -> int:
    """0 when `path` opens for DELETE access beside every other handle, else
    the Win32 error. The handle is closed at once; nothing on disk changes."""
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    k32.CloseHandle.argtypes = (wintypes.HANDLE,)
    # DELETE access, share read|write|delete, OPEN_EXISTING, BACKUP_SEMANTICS
    # (opens a dir) | OPEN_REPARSE_POINT (a link itself, never its target).
    handle = k32.CreateFileW(path, 0x00010000, 0x7, None, 3, 0x02200000, None)
    if handle == wintypes.HANDLE(-1).value:
        return ctypes.get_last_error() or -1
    k32.CloseHandle(handle)
    return 0


def busy_reason(path) -> "str | None":
    """Read-only busy test over the whole tree: ``busy`` when a process holds
    a file or dir in it in a way that refuses removal (an open file, a cwd),
    ``busy probe unreadable`` when that cannot be answered, else None. Links
    are never descended. Windows only: POSIX has no share locks, so the
    command-line proof stands alone there."""
    if os.name != "nt":
        return None
    try:
        s = os.path.abspath(os.fspath(path))
        unc = s.startswith("\\\\")
        todo = [("\\\\?\\UNC\\" + s[2:] if unc else "\\\\?\\" + s, True)]
        while todo:
            item, is_dir = todo.pop()
            err = _open_error(item)
            if err:          # 32 / 33: sharing or lock violation
                return "busy" if err in (32, 33) else "busy probe unreadable"
            for e in entries(item) if is_dir else ():
                attrs = e.stat(follow_symlinks=False).st_file_attributes
                todo.append((e.path, e.is_dir(follow_symlinks=False)
                             and not attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT))
    except OSError:
        return "busy probe unreadable"
    return None


def repo_names(seams) -> list[str]:
    """`seams.repos()` as names; raises ReposUnavailable when absent, raising
    or empty (fail closed - never a silently shorter NEVER list)."""
    try:
        names = [str(r) for r in (seams.repos() or ())]
    except Exception as exc:                                         # noqa: BLE001
        raise ReposUnavailable("repos lookup failed") from exc
    if not names:
        raise ReposUnavailable("repos lookup empty")
    return names


def never_paths(settings, seams) -> list[Path]:
    """The state dir, the workspace root itself, every
    ``settings.workspace/<repo>`` checkout and the live checkout. Raises
    ReposUnavailable when the live checkouts cannot be listed."""
    ws = getattr(settings, "workspace", None)
    out = [Path(v) for v in (getattr(settings, "state_dir", None), ws) if v]
    names = repo_names(seams)
    out += [Path(ws) / n for n in names] if ws else []
    try:
        from agentflow_loop import config
        out.append(Path(config.REPO_ROOT))
    except Exception:                                                # noqa: BLE001
        pass
    return out


def is_never(path, settings, seams) -> bool:
    """True when `path` is, sits under, or CONTAINS a never-path - the
    pre-delete re-check child 2 runs so a gate bug cannot become data loss.
    Anything unprovable (path, repos lookup, a never-path) answers True."""
    p = resolve_path(path)
    if p is None:
        return True
    try:
        ws = resolve_path(getattr(settings, "workspace", None))
        roots = [resolve_path(r) for r in never_paths(settings, seams)]
    except Exception:                                                # noqa: BLE001
        return True
    return any(r is None or p == r or p in r.parents
               or (r != ws and r in p.parents) for r in roots)
