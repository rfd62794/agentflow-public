"""The stale-trigger sweep: finish inbox triggers whose queue row is gone.

A trigger file is a wake request, not durable state - it points at a queue
row. When that row's directive file is deleted, loses its queue block, or
reaches a terminal status, the trigger can never do useful work, but
`inbox.fresh_pending` keeps it visible to `wait --until-change` until
TRIGGER_TTL_S (24 h): 21 such files kept the overseer's wait firing
instantly for ~14 h on 2026-11-16 (the Inbox_Drain_Starvation directive).
This pass `inbox.finish`es them to `done/` with an honest "stale: <reason>"
summary - the audit trail a bare delete would lose.

The result outcome is "ok" on purpose: anything else lands the key in
`inbox.failed_keys`, which the next tick removes from `state.handled`, and a
fresh-mtime file with no queue block would be re-detected as `triage:` and
regenerate the trigger forever. "ok" plus the explicit `state.handled` add
keeps the key handled regardless of which writer path created the file.

Rows still live - Review, Queued, Approved, In progress, or anything else
not terminal - are never touched: that is starved work, not garbage, and
the intake drain is what frees it.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from agentflow_loop import inbox, trigger_lifecycle

#: Trigger kinds that reference a queue row and can therefore go stale.
#: question/memory/exited keep their existing behavior.
STALE_KINDS = ("review", "review-verdict", "triage")

#: Queue-block statuses past which no work is possible.
TERMINAL = ("Done", "Superseded")

_QUEUE_BLOCK_MARK = "<!-- queue:start"


def _row_key(repo, name) -> tuple[str, str]:
    return (str(repo or "").lower(), str(name or "").lower())


def _rows(directives) -> dict:
    """(repo, name) -> directive, keyed on both queue_name and filename so a
    trigger's `file` field resolves however detect.py spelled it."""
    rows: dict = {}
    for d in directives:
        names = {str(getattr(d, "queue_name", "") or ""),
                 getattr(getattr(d, "path", None), "name", "") or ""}
        for name in names:
            rows.setdefault(_row_key(getattr(d, "repo", ""), name), d)
    return rows


def _has_queue_block(path: Path) -> bool:
    try:
        return _QUEUE_BLOCK_MARK in path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def stale_reason(trig: dict, rows: dict) -> str | None:
    """Why this queue-kind trigger can never do useful work, or None for a
    live row (and anything the scan cannot condemn - never finish on a
    maybe)."""
    repo, qname = trig.get("repo"), trig.get("file")
    if not repo or not qname:
        return "no repo/file reference"
    d = rows.get(_row_key(repo, qname))
    if d is not None:
        if not getattr(d, "has_queue_block", False):
            return "directive has no queue block"
        status = str(getattr(d, "explicit_status", "") or
                     getattr(d, "queue_label", "") or "")
        if status in TERMINAL:
            return f"row is {status}"
        if trig.get("kind") == "triage":
            # triage fires only for files without a queue block; one that
            # gained a block since detection has its premise voided.
            return "file gained a queue block since detection"
        return None                                      # live row - leave it
    raw = str(trig.get("path") or "")
    target = Path(raw) if raw else None
    if target is None or not target.exists():
        return "directive file missing"
    if not _has_queue_block(target):
        return "directive has no queue block"
    return None                     # a queue-block file the scan missed: leave it


def sweep(settings, directives, state, now: datetime, *,
          min_age_min: int = 25) -> list[str]:
    """Finish every stale queue-kind trigger older than `min_age_min`;
    returns one log line per finished trigger."""
    finished = []
    rows = None
    for path in inbox.pending(settings.inbox):
        if not inbox.older_than(path, now, min_age_min):
            continue
        try:
            trig = inbox.read(path)
        except (OSError, json.JSONDecodeError):
            continue
        if trig.get("kind") not in STALE_KINDS:
            continue
        if rows is None:
            rows = _rows(directives)
        reason = stale_reason(trig, rows)
        if reason is None:
            continue
        key = str(trig.get("key") or "")
        if key:
            state.handled.add(key)
        trigger_lifecycle.finish_stale(path, settings.done, reason)
        finished.append(f"{path.stem}: {reason}")
    return finished
