"""Claude wake minutes: <state_dir>/wake-minutes.jsonl.

The tick's own headless wakes (`claude -p` via deps.run_headless) never reach
runs.jsonl - that file is the queue's dispatch log, and a wake is not a
dispatch. tick._run_headless appends one line per run here, and the wake-minute
gate adds minutes_today to the devin reader's number so the pool
[limits] max_wake_minutes_per_day gates on sees every kind of unattended run.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from .devin import _records, _started


def record(wake_file: Path, trigger: dict, started: datetime, minutes: float) -> None:
    """Append one headless wake. `started` is naive local time, the same
    convention record_run uses for runs.jsonl; `minutes` is the measured run."""
    path = Path(wake_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = {"agent": "claude",
            "kind": str(trigger.get("kind") or ""),
            "id": str(trigger.get("id") or ""),
            "started": started.isoformat(timespec="seconds"),
            "minutes": round(float(minutes), 3)}
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(line) + "\n")


def minutes_today(wake_file: Path, now: datetime) -> float:
    """Wake minutes started since local midnight. A missing file is 0; malformed
    lines and unreadable fields are skipped - a bad record never stops the loop."""
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    total = 0.0
    for rec in _records(Path(wake_file)):
        start = _started(rec)
        if start is None or start < midnight:
            continue
        try:
            total += max(0.0, float(rec.get("minutes") or 0.0))
        except (TypeError, ValueError):
            continue
    return total
