"""Bounded, cached size of the workspace's scratch dirs (doctor's
``workspace-scratch-dirs`` line).

The scratch dirs include full clones carrying .venv/node_modules, so an
unbounded recursive size walk of all of them on every doctor run blew the
pulse flow level's 300s cap. Three bounds keep it cheap:

- each dir's walk stops after ``MAX_FILES`` entries or ``MAX_SECONDS``;
- one ``TOTAL_SECONDS`` budget covers all dirs in a pass;
- a TTL cache under state_dir (keyed by path + dir mtime) means repeat runs
  rarely walk at all.

A stopped walk reports the partial total flagged truncated - a floor, never a
measurement. Nothing here raises: an unreadable dir or a corrupt cache file
degrades to "smaller number" / "no cache", never a failed doctor run.
"""
from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Iterable
from pathlib import Path

MAX_FILES = 20_000      # entries (files + dirs) counted per dir
MAX_SECONDS = 2.0       # wall clock per dir
TOTAL_SECONDS = 15.0    # wall clock across every dir in one pass
CACHE_TTL_S = 6 * 3600
CACHE_FILE = "scratch-size-cache.json"

Walk = Callable[..., "tuple[int, bool]"]


def _is_link(entry: os.DirEntry) -> bool:
    """Symlinks and Windows junctions: neither is counted nor descended."""
    try:
        if entry.is_symlink():
            return True
        is_junction = getattr(entry, "is_junction", None)
        return bool(is_junction and is_junction())
    except OSError:
        return True


def bounded_walk(path: Path, *, max_files: int = MAX_FILES, max_seconds: float = MAX_SECONDS,
                 clock: Callable[[], float] = time.monotonic) -> tuple[int, bool]:
    """(bytes, truncated) under ``path``: an iterative os.scandir walk that
    never follows links and stops at ``max_files`` entries or ``max_seconds``.
    Best-effort - an entry that vanishes or refuses contributes 0."""
    t0 = clock()
    total, seen = 0, 0
    stack = [str(path)]
    while stack:
        try:
            with os.scandir(stack.pop()) as it:
                for entry in it:
                    seen += 1
                    if seen > max_files or clock() - t0 >= max_seconds:
                        return total, True
                    try:
                        if _is_link(entry):
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        else:
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total, False


def _load(cache_path: Path) -> dict:
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(cache_path: Path, data: dict) -> None:
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, cache_path)
    except OSError:
        pass


def _mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def measure(paths: Iterable[Path], *, state_dir: Path | str | None = None, ttl_s: float = CACHE_TTL_S,
            total_seconds: float = TOTAL_SECONDS, walk: Walk | None = None,
            now: Callable[[], float] = time.time,
            clock: Callable[[], float] = time.monotonic) -> tuple[int, bool]:
    """(total bytes, truncated) over ``paths``. With ``state_dir`` the per-dir
    results are cached for ``ttl_s`` keyed by path + mtime. Once ``total_seconds``
    is spent the remaining uncached dirs are skipped (not cached) and the
    result is flagged truncated, so later runs finish them."""
    walk = walk or bounded_walk
    cache_path = Path(state_dir) / CACHE_FILE if state_dir else None
    cache = _load(cache_path) if cache_path else {}
    t0, total, truncated, dirty = clock(), 0, False, False
    for p in paths:
        key, mtime, hit = str(p), _mtime(p), None
        entry = cache.get(key)
        if isinstance(entry, dict) and mtime is not None and entry.get("mtime") == mtime:
            try:
                if 0 <= now() - float(entry["ts"]) < ttl_s:
                    hit = (int(entry["bytes"]), bool(entry["truncated"]))
            except (KeyError, TypeError, ValueError):
                hit = None
        if hit is None:
            if clock() - t0 >= total_seconds:
                truncated = True
                continue
            size, cut = walk(p, max_seconds=min(MAX_SECONDS, max(0.0, total_seconds - (clock() - t0))))
            hit = (size, cut)
            if cache_path is not None and mtime is not None:
                cache[key] = {"mtime": mtime, "ts": now(), "bytes": size, "truncated": cut}
                dirty = True
        total += hit[0]
        truncated = truncated or hit[1]
    if dirty and cache_path is not None:
        _save(cache_path, cache)
    return total, truncated
