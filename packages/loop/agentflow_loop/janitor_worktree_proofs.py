"""Proof predicates and the busy ledger for `janitor_worktrees` (D2).

Everything here answers one question about the world - does this command line
name the worktree, is this porcelain output clean, are these two paths on one
volume, is this entry a link - or records a busy-tolerated failure for the next
pass. Split out of janitor_worktrees.py when the review-hardening findings
(F1-F7) pushed it over the 600-line ratchet: the pass reads top to bottom, the
predicates live here.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

_BUSY_JSON = "busy.json"
#: Ignored-file entries `git status --porcelain --ignored` may list and still
#: be reapable - build junk only. Anything else ignored is state, not junk.
IGNORE_JUNK = ("node_modules", ".venv", "__pycache__", ".pytest_cache")


def is_link(path: Path) -> bool:
    """Junction/symlink or unprovable - a linked worktree's root is never one."""
    try:
        from directive_queue_mcp.worktree import _is_link as fn
        return bool(fn(path))
    except Exception:                                                # noqa: BLE001
        try:
            return path.is_symlink()
        except OSError:
            return True                     # can't prove it is not one: treat it as one


def needle_hit(needle: str, cmdline: str) -> bool:
    """The worktree path occurs in the command line at a real boundary:
    `...\\sa-foo` matches but `...\\sa-foo-2` does not (the char after must be a
    separator, quote, space, chain char or end-of-string). Separators are
    normalised both ways so a forward-slash command line is seen too (F2)."""
    needle = needle.replace("/", "\\").lower()
    line = cmdline.lower().replace("/", "\\")
    start = 0
    while True:
        i = line.find(needle, start)
        if i < 0:
            return False
        after = line[i + len(needle):i + len(needle) + 1]
        if after in ("", "\\", '"', "'", " ", "\t", ";", "&", "|",
                     ")", "(", "[", "]", ",", "=", ">", "<"):
            return True
        start = i + 1


def ancestor_pids(procs: list, pid: int) -> set[int]:
    """Self plus every ancestor by the ppid chain - a janitor run nested in a
    worktree's own shell must never kill its own tree (F2)."""
    parent_of = {}
    for row in procs:
        try:
            parent_of[int(row.get("pid") or 0)] = int(row.get("ppid") or 0)
        except (TypeError, ValueError):
            continue
    out, cur = {pid}, pid
    while True:
        p = parent_of.get(cur, 0)
        if p <= 0 or p in out:
            return out
        out.add(p)
        cur = p


def porcelain_junk(status: str) -> str | None:
    """The first ignored entry that is not known junk, or `dirty` for any
    tracked change - None when the tree is clean or carries only known junk.
    `git status --porcelain --ignored` shows `!! <path>` for ignored files:
    a `.env` or a data dir is evidence the tree holds state quarantine would
    bury (F5)."""
    for line in status.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if not stripped.startswith("!!"):
            return "dirty"
        name = stripped[2:].strip().strip('"').rstrip("/\\")
        if not any(name == j or name.endswith("/" + j) or name.endswith("\\" + j)
                   for j in IGNORE_JUNK):
            return f"ignored file ({name[:60]})"
    return None


def same_volume(a: Path, b: Path) -> bool:
    """One device check: os.rename only works in-device; quarantine must never
    fall back to copy+delete (F4). Drive letters cover paths that do not
    exist yet; st_dev is the proof when both can be statted."""
    if os.path.splitdrive(str(a))[0].lower() != os.path.splitdrive(str(b))[0].lower():
        return False
    try:
        return os.stat(a).st_dev == os.stat(b).st_dev
    except OSError:
        return True                     # same drive letter; assume same volume


def busy_store(settings) -> Path:
    return Path(settings.state_dir) / "janitor" / _BUSY_JSON


def busy_load(settings) -> dict:
    try:
        data = json.loads(busy_store(settings).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def busy_save(settings, data: dict) -> None:
    path = busy_store(settings)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")
    except OSError:
        pass


def busy_hit(settings, path: Path, cfg, out) -> bool:
    """One busy-tolerated failure: record blockers + the retry counter. True
    when this pass should still skip quietly; False -> errors entry."""
    store = busy_load(settings)
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = 0.0
    slot = store.get(str(path)) or {}
    tries = int(slot.get("tries") or 0) if float(slot.get("mtime") or 0) == mtime else 0
    tries += 1
    store[str(path)] = {"tries": tries, "mtime": mtime}
    busy_save(settings, store)
    return tries <= cfg["max_busy_retries"]


def busy_blockers(holders: list) -> list[dict]:
    out = []
    for r in holders:
        try:
            age = max(0.0, time.time() - float(r.get("created") or 0))
        except (TypeError, ValueError):
            age = 0.0
        out.append({"pid": r.get("pid"), "name": r.get("name"), "age_s": round(age)})
    return out
