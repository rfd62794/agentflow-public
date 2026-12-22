"""Holder detection and the one-at-a-time run lock for the Devin store
janitor. Every uncertainty is a hold; nothing here ever forces a lock or a
live store open for writing."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing, suppress
from pathlib import Path

RUN_LOCK_NAME = "devin-store-janitor.lock"


def _process_rows(seams):
    lister = getattr(seams, "list_processes", None)
    if lister is None:
        return None
    try:
        return lister() or []
    except Exception:                                                    # noqa: BLE001
        return None


def _is_devin_image(row: dict) -> bool:
    name = str(row.get("name") or "").strip().lower()
    return name in ("devin", "devin.exe")


def hold_reason(path: Path, seams) -> str | None:
    """None = clear to swap; a string = defer. Detection is the devin.exe
    image first, then lock/WAL evidence; the sqlite probe is strictly mode=ro
    so it cannot checkpoint or remove a WAL."""
    rows = _process_rows(seams)
    if rows is None:
        return "process list unavailable"
    devin = next((p for p in rows if isinstance(p, dict) and _is_devin_image(p)),
                 None)
    if devin is not None:
        return f"pid {devin.get('pid')} is a live devin.exe image"
    try:
        needle = str(path).lower()
        hit = next((p for p in rows if isinstance(p, dict)
                    and needle in str(p.get("cmdline") or "").lower()), None)
    except Exception:                                                    # noqa: BLE001
        return "process list unavailable"
    if hit is not None:
        return f"pid {hit.get('pid')} command line names the store"
    try:
        locks = path.parent / "session_locks"
        if locks.is_dir() and any(locks.iterdir()):
            return f"stale session_locks non-empty with no live devin.exe ({locks})"
        wal = path.with_name(path.name + "-wal")
        if wal.is_file() and wal.stat().st_size > 0:
            return f"stale -wal present with no live devin.exe ({wal})"
    except OSError as exc:
        return f"hold probe unreadable: {exc}"
    try:
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True,
                                     timeout=2)) as con:
            con.execute("select count(*) from sqlite_master").fetchone()
    except (sqlite3.Error, OSError) as exc:
        return f"read-only probe refused: {exc}"
    return None


def pid_alive(seams, pid: int) -> bool | None:
    probe = getattr(seams, "pid_alive", None)
    if probe is not None:
        try:
            return bool(probe(pid))
        except Exception:                                                # noqa: BLE001
            return None
    try:
        from directive_queue_mcp import runner
        return bool(runner.pid_alive(pid))
    except Exception:                                                    # noqa: BLE001
        return None


def acquire_run_lock(settings, seams):
    """(lock_path, None) when this pass owns the one swap slot; (None, reason)
    otherwise. A lock whose pid is proven dead is removed once and retried."""
    root = getattr(settings, "state_dir", None)
    if not root:
        return None, "run lock unavailable: no state_dir"
    lock = Path(root) / RUN_LOCK_NAME
    try:
        Path(root).mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return None, f"run lock unavailable: {exc}"
    payload = json.dumps({"pid": os.getpid(), "at": time.time()})
    for _attempt in (1, 2):
        try:
            fd = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        except FileExistsError:
            try:
                info = json.loads(lock.read_text(encoding="utf-8"))
                pid = int(info.get("pid") or 0)
            except (OSError, ValueError, TypeError):
                return None, "run lock unreadable; refusing a second swap"
            alive = pid_alive(seams, pid) if pid else None
            if alive is not False:
                return None, (f"run lock held by pid {pid}" if alive
                              else "run lock holder unverifiable; refusing a second swap")
            try:
                lock.unlink()
            except OSError as exc:
                return None, f"stale run lock could not be removed: {exc}"
            continue
        except OSError as exc:
            return None, f"run lock unavailable: {exc}"
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        return lock, None
    return None, "run lock contention"


def release_run_lock(lock) -> None:
    if lock is not None:
        with suppress(OSError):
            Path(lock).unlink(missing_ok=True)
