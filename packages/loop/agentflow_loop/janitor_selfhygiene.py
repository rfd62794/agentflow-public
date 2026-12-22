"""The janitor's own ledger hygiene: rotate a ledger whose rename is refused.

A long-lived Windows writer can hold a JSONL ledger open so the atomic rename
into quarantine fails even though the file remains readable and appendable.
For that one failure class the rotation is copy + verify + in-place truncate:
the complete old bytes land in the normal trash day folder, while the source
keeps only its recent whole-line tail. Every byte move happens under
ledgers.locked(path), the same sidecar lock append_path uses, so a cooperating
writer blocks briefly and then appends after the truncation instead of losing
a line.
"""

from __future__ import annotations

import errno
import os
import shutil
import uuid
from datetime import datetime
from pathlib import Path

from agentflow_loop import ledgers

KEEP_TAIL_BYTES = 1024 * 1024
_LOCK_TIMEOUT_S = 5.0


def sharing_or_access(error) -> bool:
    """True only for the rename-refusal class copy+truncate exists for."""
    if error is None:
        return False
    if isinstance(error, PermissionError):
        return True
    winerror = getattr(error, "winerror", None)
    if winerror in (5, 32, 33):
        return True
    return getattr(error, "errno", None) in (
        errno.EACCES, errno.EPERM, errno.EBUSY, errno.ETXTBSY)


def _dest(settings, path: Path, now: datetime) -> Path:
    return (Path(settings.state_dir) / "janitor" / "trash" / f"{now:%Y-%m-%d}"
            / f"{path.name}-{uuid.uuid4().hex[:8]}")


def _whole_line_tail(handle, size: int, keep_bytes: int) -> bytes:
    """The last whole lines within keep_bytes; never half of the first line."""
    if size <= 0:
        return b""
    start = max(0, size - max(0, int(keep_bytes)))
    if start == 0:
        handle.seek(0)
        return handle.read()
    handle.seek(start - 1)
    boundary = handle.read(1) == b"\n"
    handle.seek(start)
    chunk = handle.read(size - start)
    if boundary:
        return chunk
    cut = chunk.find(b"\n")
    return b"" if cut < 0 else chunk[cut + 1:]


def rotate_held(settings, path, now) -> str | None:
    """Copy `path` into the janitor trash and truncate it in place.

    Returns the verified copy's path, or None without touching the source when
    the copy cannot be made or verified. The caller uses this only after the
    plain rename failed with a sharing/access error; it is never the rotation
    for a file the rename could move.
    """
    path = Path(path)
    try:
        if not path.is_file():
            return None
        dest = _dest(settings, path, now)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with ledgers.locked(path, timeout=_LOCK_TIMEOUT_S):
            shutil.copyfile(path, dest)
            source_size = path.stat().st_size
            if dest.stat().st_size != source_size:
                return None
            with open(path, "r+b") as handle:
                handle.seek(0, os.SEEK_END)
                size = handle.tell()
                tail = _whole_line_tail(handle, size, KEEP_TAIL_BYTES)
                handle.seek(0)
                handle.write(tail)
                handle.truncate()
                handle.flush()
                os.fsync(handle.fileno())
        return str(dest)
    except (OSError, TimeoutError):
        return None


def own_ledger_over_cap(settings) -> int | None:
    """janitor.jsonl's byte size when it is over its registered cap, else None."""
    try:
        path = Path(settings.state_dir) / "janitor.jsonl"
        size = path.stat().st_size if path.exists() else 0
    except OSError:
        size = 0
    cap = next((entry.max_bytes for entry in ledgers.LEDGERS
                if entry.name == "janitor"), 0)
    return size if cap and size > cap else None


def mark_ledgers_front(cursors) -> None:
    """Set the one-time cursor-store flag putting ledgers first next pass."""
    if cursors is None:
        return
    data = getattr(cursors, "_data", {})
    data["front_once"] = "ledgers"
    getattr(cursors, "_flush")()


def consume_front_once(cursors, kind_order: list[str]) -> list[str]:
    """Consume mark_ledgers_front's flag and return the reordered kind list."""
    if cursors is None:
        return kind_order
    data = getattr(cursors, "_data", {})
    if "front_once" not in data:
        return kind_order
    front = data.pop("front_once", None)
    getattr(cursors, "_flush")()
    if front not in kind_order:
        return kind_order
    return [front] + [kind for kind in kind_order if kind != front]
