"""Parsed directive rows, reused while a file's bytes are unchanged.

Three in four directives are Done or Superseded and never change again, yet
every scan re-parsed all of them: ~0.7 s for AgentFlow's ~1,000 files on every
tick, board render and MCP call of a long-lived process. Reading and hashing
the bytes costs ~25 ms, so the key is the content itself - no mtime-granularity
window where a same-size rewrite could hand back a stale row. Rows are frozen;
a hit only refreshes last_modified from the current stat. scanner.scan_workspace
is the one caller; it passes its own parse_directive, so a test that patches
that still sees every miss.
"""

from __future__ import annotations

import hashlib
import threading
from dataclasses import replace
from pathlib import Path

_PARSED: dict[tuple[str, str], tuple[bytes, object]] = {}
# MCP tools run in a threadpool and the web board serves from threads: scans overlap.
_PARSED_LOCK = threading.Lock()


def cached(repo_name: str, path: Path, parse):
    """parse(repo_name, path, text), reusing the last parse of identical bytes."""
    data = path.read_bytes()
    digest = hashlib.blake2b(data, digest_size=16).digest()
    key = (str(path), repo_name)
    hit = _PARSED.get(key)
    if hit is not None and hit[0] == digest:
        info = hit[1]
        mtime = path.stat().st_mtime
        return info if info.last_modified == mtime else replace(info, last_modified=mtime)
    # read_text's universal newlines, so a hit and a miss parse the same text
    text = data.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    info = parse(repo_name, path, text)
    with _PARSED_LOCK:
        _PARSED[key] = (digest, info)
    return info


def prune(workspace_root: Path, seen: set[tuple[str, str]]) -> None:
    """Drop cached rows under this workspace that the scan no longer found
    (deleted files, removed worktrees), so a long-lived process stays bounded."""
    root = Path(workspace_root)
    with _PARSED_LOCK:
        stale = [k for k in _PARSED if k not in seen and Path(k[0]).is_relative_to(root)]
        for key in stale:
            del _PARSED[key]


def clear() -> None:
    with _PARSED_LOCK:
        _PARSED.clear()
