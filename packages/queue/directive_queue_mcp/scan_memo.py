"""Per-process memo for the dispatch path's workspace reads.

scanner.scan_workspace re-parses every directive of every repo on each call,
and spent.index re-parses one repo's set. The 2026-11-23 py-spy measurement
put ~29% of a redispatch row's ~10 min of core inside balance._scan ->
scanner.scan_workspace and ~17% inside spent.index (Dispatch_Per_Row_Cost).
This module memoizes both per process, keyed by (root, a cheap signature of
the repo's docs/directives file set): mtime_ns + size per *.md, collected by
os.scandir stat only - no file is read or parsed for the check.

A directory mtime alone does NOT change when a file is edited in place, which
is exactly how a queue status write lands (os.replace over the same path), so
the signature - never the invalidate() hook - is the correctness mechanism:
a claim written by another process (the CLI, a peer install's writer) calls
no hook here and must still be seen, or admission._running could undercount a
freshly claimed row and over-admit. invalidate() is only the optimisation for
writes this process makes itself (store.commit_status calls it on every queue
write, service._dispatch at the launch choke point); the decision that
actually claims a row re-reads that one file uncached regardless.

TTL_S bounds a hit whose signature cannot see the change - a file rewritten
to an identical size inside the filesystem's timestamp granularity - at 30 s.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

TTL_S = 30.0

_SCAN_CACHE: dict = {}
_INDEX_CACHE: dict = {}


def _md_files(directives_dir: Path):
    """Every *.md under a directives dir, recursively - the same set
    scanner.discover_directive_files reads (TEMPLATE.MD excluded)."""
    try:
        entries = list(os.scandir(directives_dir))
    except OSError:
        return
    for entry in entries:
        try:
            if entry.is_dir(follow_symlinks=False):
                yield from _md_files(Path(entry.path))
            elif entry.name.upper() != "TEMPLATE.MD" \
                    and entry.name.upper().endswith(".MD"):
                yield Path(entry.path)
        except OSError:
            continue


def _repo_signature(repo_path: Path) -> tuple:
    """A stat-only signature of one repo's directive files: the same
    dirs the readers consult (scanner._directive_dirs' docs/directives +
    top-level directives/ pair), every *.md under them as
    (path, mtime_ns, size). Any add, drop, rename or in-place edit changes it."""
    out = []
    for base in (repo_path / "docs" / "directives", repo_path / "directives"):
        if not base.is_dir():
            continue
        for f in _md_files(base):
            try:
                st = f.stat()
                out.append((str(f), st.st_mtime_ns, st.st_size))
            except OSError:
                out.append((str(f), None, None))      # vanished mid-walk: a change too
    return tuple(sorted(out))


def _workspace_signature(workspace_root: Path) -> tuple:
    """The memo key's signature half: the repo set plus every repo's file
    signature - one stat walk, no parsing."""
    from directive_queue_mcp import scanner
    try:
        repos = scanner.discover_repos(workspace_root)
    except Exception:                                                # noqa: BLE001
        return ((str(workspace_root), "undiscoverable"),)
    return tuple((str(r), _repo_signature(r)) for r in repos)


def scan_workspace(workspace_root) -> list:
    """scanner.scan_workspace memoized per process; returns a fresh list each
    call so a caller's own list mutation never reaches the cached one."""
    from directive_queue_mcp import scanner
    root = Path(workspace_root)
    key = os.path.normpath(str(root))
    now = time.monotonic()
    sig = _workspace_signature(root)
    hit = _SCAN_CACHE.get(key)
    if hit is not None and hit[0] == sig and now < hit[1]:
        return list(hit[2])
    rows = scanner.scan_workspace(root)
    _SCAN_CACHE[key] = (sig, now + TTL_S, rows)
    return list(rows)


def index(repo_root):
    """spent.index(repo_root) memoized the same way. The shared Index is the
    cache - callers treat it read-only, and every caller already does."""
    from directive_queue_mcp import spent
    root = Path(repo_root)
    key = os.path.normpath(str(root))
    now = time.monotonic()
    sig = _repo_signature(root)
    hit = _INDEX_CACHE.get(key)
    if hit is not None and hit[0] == sig and now < hit[1]:
        return hit[2]
    idx = spent.index(root)
    _INDEX_CACHE[key] = (sig, now + TTL_S, idx)
    return idx


def invalidate() -> None:
    """Drop every memoized answer. Called by store.commit_status on every
    queue write this process makes and by service._dispatch at the launch
    choke point - an optimisation only; the signature check alone already
    catches a write no hook can see (another process's claim)."""
    _SCAN_CACHE.clear()
    _INDEX_CACHE.clear()
