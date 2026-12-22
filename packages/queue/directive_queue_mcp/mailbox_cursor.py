"""The mailbox read cursor's file home: the (seq, key) pair under ~/.agentflow.

Split out of mailbox_client (Mailbox_History_And_Backlog_Directive). The file
format and its I/O lived there while a cursor write was a plain write_text - a
torn or locked write read back as "no cursor" and the next read replayed the
whole retained history (the 1,066-message flood measured 2026-10-08). Now the
write is atomic (a temp file in the same directory, then os.replace), the
previous value is kept in <name>.cursor.bak, and a missing-or-corrupt main file
falls back to it - only both files absent reports a fresh reader, which is what
the first-read guard in the bounded mailbox_read needs to know.

mailbox_client re-exports cursor_pair, cursor_path, read_cursor and
write_cursor so every existing import keeps working.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path

#: A bare mid in a cursor file: <ULID>-<install> (legacy-ish; the current format
#: is the {"seq","key"} dict, a bare integer before it). Anything else the file
#: holds is corrupt, not a key floor.
_MID_RE = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}-.+$")


def cursor_pair(value) -> tuple[int, str]:
    """(seq floor, key floor) from anything a cursor can be: None, an int or digit str
    (the legacy integer id), a mid str, a (seq, key) pair or the {"seq","key"} dict."""
    if value is None:
        return (0, "")
    if isinstance(value, dict):
        return (int(value.get("seq") or 0), str(value.get("key") or ""))
    if isinstance(value, (list, tuple)):
        parts = list(value) + [0, ""]
        return (int(parts[0] or 0), str(parts[1] or ""))
    text = str(value).strip()
    if not text:
        return (0, "")
    if text.startswith("{"):
        try:
            return cursor_pair(json.loads(text))
        except ValueError:
            return (0, "")
    if text.lstrip("-").isdigit():
        return (int(text), "")
    return (0, text)


def cursor_path(name: str) -> Path:
    return Path.home() / ".agentflow" / f"mailbox-{name}.cursor"


def _parse(text: str) -> tuple[int, str] | None:
    """The cursor a file holds: the {"seq","key"} dict, a bare integer (the
    pre-mid format), or a bare mid. None when the contents are not a cursor at
    all - corrupt, and cursor_state falls back to the backup."""
    text = text.strip()
    if not text:
        return None
    if text.lstrip("-").isdigit():
        return (int(text), "")
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except ValueError:
            return None
        if isinstance(data, dict) and ("seq" in data or "key" in data):
            return cursor_pair(data)
        return None
    return (0, text) if _MID_RE.match(text) else None


def cursor_state(path) -> tuple[tuple[int, str], str]:
    """((seq, key), where it came from): "file" the cursor itself parsed, "bak" a
    missing or corrupt main file recovered through <path>.bak, "fresh" neither
    file exists at all (a reader name that never wrote), "corrupt" the file is
    unreadable and the backup could not help. The pair is always safe to use."""
    path = Path(path)
    exists = path.exists()
    try:
        pair = _parse(path.read_text(encoding="utf-8"))
        if pair is not None:
            return pair, "file"
    except OSError:
        pass
    try:
        pair = _parse(Path(str(path) + ".bak").read_text(encoding="utf-8"))
        if pair is not None:
            return pair, "bak"
    except OSError:
        pass
    return (0, ""), "corrupt" if exists else "fresh"


def read_cursor(path) -> tuple[int, str]:
    return cursor_state(path)[0]


def write_cursor(path, cursor) -> None:
    """Atomically replace the cursor file - a temp file in the same directory,
    then os.replace - keeping the previous contents in <path>.bak first, so a
    torn or interrupted write can never masquerade as 'never read anything'."""
    seq, key = cursor_pair(cursor)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        Path(str(path) + ".bak").write_text(path.read_text(encoding="utf-8"),
                                           encoding="utf-8")
    except OSError:
        pass                            # no previous value to keep (or unreadable)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".",
                              suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"seq": seq, "key": key}))
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def adopt_cursor(from_name: str, to_name: str) -> tuple[int, str]:
    """Fold `from_name`'s read position into `to_name`'s: each floor moves to the
    furthest point either cursor reached, never backwards - a stale name cannot
    reset what a newer one already read. Returns the cursor now on `to_name`."""
    old = read_cursor(cursor_path(from_name))
    cur = read_cursor(cursor_path(to_name))
    merged = (max(cur[0], old[0]), max(cur[1], old[1]))
    if merged != cur:
        write_cursor(cursor_path(to_name), merged)
    return merged
