"""The janitor's archive files: `<archive_dir>/YYYY-MM.jsonl`, one JSON line
per record, keyed by the record's own month (Mailbox_Janitor_Directive).

Append-only and never deleted: every record older than archive_after_days -
and every record about to be pruned, whatever its age - lands here first,
fsynced, and is verified read back in the same run before the live store
loses it. A record already present (by archive_key: its mid, or its content
key when mid-less) is skipped, so a re-run appends nothing.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path


def archive_key(rec: dict) -> str:
    """The id the archive dedupes on: the record's mid, else its content key."""
    mid = str(rec.get("mid") or "")
    if mid:
        return f"mid:{mid}"
    from .mailbox_mid import content_alias          # lazy: pulls mailbox_relay
    return f"content:{content_alias(rec)}"


def month_stem(at: datetime) -> str:
    """The `YYYY-MM` a record's `at` names its archive file by."""
    return f"{at:%Y-%m}"


def load_archive_keys(path: Path) -> set[str]:
    """Every archive_key already in a month file ({} when absent/unparseable)."""
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return set()
    out = set()
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.add(archive_key(rec))
    return out


def append_archive(path: Path, records: list[dict]) -> int:
    """Append the records as JSON lines and fsync before returning a count.
    The seam run() calls before any removal - a failure must reach the caller
    with the live store untouched."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        for rec in records:
            handle.write(json.dumps(rec) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    return len(records)
