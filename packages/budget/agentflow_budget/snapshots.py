"""plan-usage.jsonl: the status line's append-only log of official plan windows.

One line per change, written only by `agentflow statusline` (spec L1/L10):

    {"ts": <iso local>, "session_id": ..., "model": <model.id>,
     "five_hour": {"pct": .., "resets_at": <epoch>}, "seven_day": {...}}

Every other consumer reads, never writes. A window is "fresh" while its newest
snapshot is under FRESH_AFTER old; past that the ledgers fall back to the
transcript estimator's numbers marked (est.).
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from pathlib import Path

FRESH_AFTER = timedelta(minutes=30)
MAX_LINES = 5000
KEEP = timedelta(days=30)
# The 5000-line trim reads the whole file; ~130 bytes/line means that can only
# matter past this size, so smaller files are never re-read.
_TRIM_CHECK_BYTES = 400_000


def _ts(entry: dict) -> datetime | None:
    try:
        return datetime.fromisoformat(str(entry.get("ts") or "")).astimezone()
    except (TypeError, ValueError):
        return None


def read(path) -> list[dict]:
    """Every well-formed line, file order (oldest first). Missing file -> []."""
    out = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    out.append(obj)
    except OSError:
        pass
    return out


def latest(path, now: datetime) -> tuple[dict | None, timedelta | None]:
    """The newest snapshot and its age; (None, None) when the log is empty."""
    for entry in reversed(read(path)):
        ts = _ts(entry)
        if ts is not None:
            return entry, now - ts
    return None, None


def fresh(path, now: datetime) -> dict | None:
    """The newest snapshot when it is under FRESH_AFTER old, else None."""
    entry, age = latest(path, now)
    if entry is not None and age is not None and age < FRESH_AFTER:
        return entry
    return None


def _read_last_line(path) -> str | None:
    try:
        if not os.path.exists(path):
            return None
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            if size == 0:
                return None
            chunk = 4096
            data = b""
            pos = size
            while pos > 0:
                step = min(chunk, pos)
                pos -= step
                f.seek(pos)
                data = f.read(step) + data
                if data.count(b"\n") >= 2 or pos == 0:
                    break
            lines = data.splitlines()
            if not lines:
                return None
            last = lines[-1].decode("utf-8", errors="replace").strip()
            return last or None
    except OSError:
        return None


def _window_changed(key: str, current: dict | None, last_obj: dict | None) -> bool:
    if current is None:
        return False
    prev = (last_obj or {}).get(key)
    if prev is None:
        return True
    return (prev.get("pct") != current.get("pct")
            or prev.get("resets_at") != current.get("resets_at"))


def _trim(path, now: datetime) -> None:
    """When the file exceeds MAX_LINES, drop lines older than KEEP."""
    try:
        if os.path.getsize(path) < _TRIM_CHECK_BYTES:
            return
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = [l for l in f.read().splitlines() if l.strip()]
        if len(lines) <= MAX_LINES:
            return
        cutoff = now - KEEP
        kept = []
        for line in lines:
            try:
                ts = datetime.fromisoformat(
                    json.loads(line).get("ts", "")).astimezone()
            except (ValueError, TypeError, AttributeError):
                continue
            if ts >= cutoff:
                kept.append(line)
        tmp = str(path) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(kept) + ("\n" if kept else ""))
        os.replace(tmp, path)
    except OSError:
        pass


def append(path, session_id, model, five_hour: dict | None,
           seven_day: dict | None, now: datetime | None = None) -> bool:
    """Append one snapshot line when either window's pct or resets_at differs
    from the last line (always appends to an empty log). Returns True when a
    line was written. Never raises: callers are status-line scripts."""
    try:
        now = now or datetime.now().astimezone()
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        last_obj = None
        last_line = _read_last_line(path)
        if last_line:
            try:
                last_obj = json.loads(last_line)
            except ValueError:
                last_obj = None
        changed = (last_obj is None
                   or _window_changed("five_hour", five_hour, last_obj)
                   or _window_changed("seven_day", seven_day, last_obj))
        if not changed:
            return False
        entry = {"ts": now.isoformat(), "session_id": session_id, "model": model,
                 "five_hour": five_hour, "seven_day": seven_day}
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
        _trim(path, now)
        return True
    except Exception:
        return False
