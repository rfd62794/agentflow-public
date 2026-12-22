"""The queue lane's rotation cursor (Flow_Watch_Step_Budget).

{"unit": "<kind>:<key>", "at": iso} - the work unit the last budgeted
queue_maintenance pass completed - "row:Repo/File.md" or a sweep name -
so the next pass starts after it and a short share rotates through the
ring instead of re-sorting from the head and starving the same tail
every pass. Atomic write, corrupt-tolerant read - the same discipline
pulse's PHASES_FILE uses.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime
from pathlib import Path

from directive_queue_mcp import scanner as _qscanner

CURSOR_FILE = "queue-cursor.json"


def _row_key(d) -> str | None:
    """The unit key the cursor and deferred_rows name a directive row by:
    'Repo/File.md' - or None for a row the loop's own repo/file guard drops."""
    repo = getattr(d, "repo", None)
    path = getattr(d, "path", None)
    file = _qscanner.queue_name(path) if path is not None else None
    return f"{repo}/{file}" if repo and file else None


def _load_cursor(settings) -> str | None:
    """The persisted unit key ('sweep:janitor pass' / 'row:R/B.md'), or None."""
    state_dir = getattr(settings, "state_dir", None)
    if not state_dir:
        return None
    try:
        data = json.loads(
            (Path(state_dir) / CURSOR_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    unit = data.get("unit") if isinstance(data, dict) else None
    return str(unit) if unit else None


def _save_cursor(settings, unit: str | None) -> None:
    """Atomically write the last completed unit - a failed write loses the
    resume point, never the pass, so it fails soft like the pulse's own.
    unit=None clears the cursor: a pass that walked the whole ring ends on
    the cursor unit itself, so saving it would pin the next pass to the
    same rotated start forever (peer re-review N1)."""
    state_dir = getattr(settings, "state_dir", None)
    if not state_dir:
        return
    if not unit:
        try:
            (Path(state_dir) / CURSOR_FILE).unlink(missing_ok=True)
        except OSError:
            pass
        return
    try:
        Path(state_dir).mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=Path(state_dir), suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(
                {"unit": unit,
                 "at": datetime.now().isoformat(timespec="seconds")},
                indent=1) + "\n")
        os.replace(tmp, Path(state_dir) / CURSOR_FILE)
    except OSError:
        pass
