"""The hidden workers' data for `agentflow watch` (Headless Overseers directive).

The resident Devin overseer driver and the Claude controller beat are headless
by design - this module is how they stay visible anyway: worker rows for the
RUNS pane (alive = lock/lease pid lives), their two event streams merged
newest-first for the chat feed, and the detail lines `o`/enter renders for one
worker's log. Pure collection - nothing here writes.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

#: Worker event streams get their colors in the feed: Devin green, Claude
#: orange, red for any alert/error line.
WORKER_STYLES = {"devin-overseer": "bold green", "claude-controller": "bold orange1"}

EVENT_TAIL = 40         # per-worker records read into the merged feed
EVENTS_LIMIT = 60       # merged rows kept for the feed
DETAIL_EVENTS = 80      # records the detail pane renders for one worker
EVENT_READ_BYTES = 256 * 1024


@dataclass(frozen=True)
class WorkerRow:
    key: str            # "devin-overseer" | "claude-controller" | "run:<repo>/<file>"
    title: str
    alive: bool
    age_s: float | None  # seconds since the worker's event log last moved
    log: str            # the event log path `o` tails


@dataclass(frozen=True)
class WorkerEvent:
    ts: str             # display stamp (HH:MM from the record's iso ts)
    sort_ts: str        # the record's full iso ts - the merge sort key
    worker: str         # "devin-overseer" | "claude-controller"
    level: str          # info | alert | error
    text: str


def _log_age_s(log: str, now: datetime) -> float | None:
    """Seconds since the event log was last written; None when it does not exist."""
    if not log:
        return None
    try:
        return max(0.0, now.timestamp() - Path(log).stat().st_mtime)
    except OSError:
        return None


def worker_rows(settings, now: datetime, runs: tuple,
                pid_alive) -> tuple[WorkerRow, ...]:
    """The hidden workers' side-column rows: the Devin overseer driver (alive
    while its lock pid lives), the Claude controller (alive while its lease
    holder's pid lives), then the live dispatch runs."""
    from agentflow_loop import controller_beat, overseer_driver

    rows = []
    dpid = overseer_driver.driver_pid(settings)
    dlog = overseer_driver.events_path(settings)
    rows.append(WorkerRow(key=overseer_driver.WORKER, title=overseer_driver.WORKER,
                          alive=bool(dpid and pid_alive(dpid)),
                          age_s=_log_age_s(str(dlog), now), log=str(dlog)))
    held = controller_beat.controller_held(settings.state_dir, pid_alive)
    clog = controller_beat.events_path(settings)
    rows.append(WorkerRow(key=controller_beat.WORKER, title=controller_beat.WORKER,
                          alive=bool(held), age_s=_log_age_s(str(clog), now), log=str(clog)))
    for row in runs:
        if row.state == "alive":
            rows.append(WorkerRow(key=f"run:{row.key}", title=row.title, alive=True,
                                  age_s=_log_age_s(row.log, now), log=row.log))
    return tuple(rows)


def events_tail(path: Path, n: int = EVENT_TAIL) -> list[dict]:
    """The last n jsonl records of a worker's event file; [] when absent."""
    try:
        with open(path, "rb") as handle:
            handle.seek(0, 2)
            end = handle.tell()
            handle.seek(max(0, end - EVENT_READ_BYTES))
            text = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    out = []
    for line in text.splitlines()[-n:]:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def worker_events(settings, limit: int = EVENTS_LIMIT) -> tuple[WorkerEvent, ...]:
    """Recent lines from both hidden workers' event streams, merged newest first."""
    from agentflow_loop import controller_beat, overseer_driver

    sources = ((overseer_driver.events_path(settings), overseer_driver.WORKER),
               (controller_beat.events_path(settings), controller_beat.WORKER))
    rows = []
    for path, worker in sources:
        for rec in events_tail(path):
            rows.append(WorkerEvent(ts=str(rec.get("ts") or "")[11:16] or "?",
                                    sort_ts=str(rec.get("ts") or ""),
                                    worker=str(rec.get("worker") or worker),
                                    level=str(rec.get("level") or "info"),
                                    text=str(rec.get("text") or "")[:400]))
    rows.sort(key=lambda e: e.sort_ts, reverse=True)
    return tuple(rows[:limit])


def detail_lines(workers: tuple[WorkerRow, ...], key: str, age) -> list[str]:
    """The detail pane's lines for one worker: header, its log path, then the
    recent event records. `age` is watch._age - passed in so this module stays
    free of the app's helpers."""
    row = next((w for w in workers if w.key == key), None)
    if row is None:
        return ["select a worker to tail its event log"]
    ago = age(row.age_s) if row.age_s is not None else "never"
    lines = [f"{row.title}  ({'alive' if row.alive else 'down'}, last event {ago} ago)",
             row.log]
    records = events_tail(Path(row.log), n=DETAIL_EVENTS)
    if not records:
        return lines + ["(no events yet)"]
    for rec in records:
        lines.append(f"{str(rec.get('ts') or '')[11:19]} "
                     f"{rec.get('kind') or 'event'}: {rec.get('text') or ''}")
    return lines
