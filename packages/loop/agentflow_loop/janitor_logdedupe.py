"""Per-row janitor ledger dedupe.

The row kinds classify the same mostly-unchanged worktrees on every pass. Their
out lists stay complete for the operator, but the ledger only needs a row when
its decision changes (or after the configured re-log interval). This module is
the small stateful filter behind janitor._log_row: ledger rows are keyed by
``kind|path`` and digested from decision fields, never from timestamps.
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime
from pathlib import Path

MAX_ENTRIES = 5000
BYTES_BUCKET = 1024 * 1024
STATE_NAME = "logged_rows.json"


def _now_ts(now) -> float:
    if hasattr(now, "timestamp"):
        return float(now.timestamp())
    try:
        return float(now)
    except (TypeError, ValueError):
        return datetime.now().timestamp()


def _bytes_bucket(value):
    if value is None:
        return None
    try:
        return int(value) // BYTES_BUCKET
    except (TypeError, ValueError):
        return None


def digest_fields(fields: dict) -> str:
    row_status = fields.get("row", fields.get("row_status", fields.get("state")))
    material = {
        "class": fields.get("class"),
        "reason": fields.get("reason"),
        "proof": fields.get("proof"),
        "row": row_status,
        "bytes_bucket": _bytes_bucket(fields.get("bytes")),
    }
    encoded = json.dumps(material, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def should_log(dedupe: "LogDedupe", kind: str, path, fields: dict, now) -> bool:
    """Functional wrapper over LogDedupe.should_log for seam-style call sites."""
    return dedupe.should_log(kind, path, fields, now)


class LogDedupe:
    """The `<state_dir>/janitor/logged_rows.json` row-decision cache."""

    def __init__(self, settings, relog_hours):
        self._path = Path(settings.state_dir) / "janitor" / STATE_NAME
        self.relog_s = max(0.0, float(relog_hours)) * 3600
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        self._data = data if isinstance(data, dict) else {}
        self._dirty = False
        before = len(self._data)
        self._enforce_cap()
        self._dirty = len(self._data) != before

    def should_log(self, kind: str, path, fields: dict, now) -> bool:
        """True for a first/changed/stale row decision; False for an unchanged one."""
        key = f"{kind}|{path}"
        digest = digest_fields(fields)
        ts = _now_ts(now)
        rec = self._data.get(key)
        if isinstance(rec, dict) and rec.get("digest") == digest:
            try:
                if ts - float(rec.get("ts") or 0) < self.relog_s:
                    return False
            except (TypeError, ValueError):
                pass
        self._data[key] = {"digest": digest, "ts": ts}
        self._enforce_cap()
        self._dirty = True
        return True

    def _enforce_cap(self) -> None:
        extra = len(self._data) - MAX_ENTRIES
        if extra <= 0:
            return
        def age(item):
            try:
                return float(item[1].get("ts") or 0)
            except (AttributeError, TypeError, ValueError):
                return 0.0
        for key, _rec in sorted(self._data.items(), key=age)[:extra]:
            self._data.pop(key, None)

    def flush(self) -> None:
        """Persist the cache once at pass end; never raises."""
        if not self._dirty:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_name(self._path.name + ".tmp")
            tmp.write_text(json.dumps(self._data, sort_keys=True), encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError:
            pass
        self._dirty = False


def log_row(settings, entry: dict, ctx: dict, *, now=None, key=None,
            fields=None) -> bool:
    """Log one row decision through the ctx's LogDedupe.

    This is the implementation behind janitor._log_row. Reaped rows, errors,
    progress records and pass records do not come through here; they always log.
    """
    from agentflow_loop.janitor_quarantine import _log
    dedupe = ctx.get("dedupe") if isinstance(ctx, dict) else None
    if dedupe is None or entry.get("class") == "reapable":
        _log(settings, entry)
        return True
    row_key = key if key is not None else entry.get("path")
    if row_key is None and entry.get("pid") is not None:
        row_key = f"pid:{entry['pid']}"
    if not entry.get("kind") or row_key is None:
        _log(settings, entry)
        return True
    when = now if now is not None else datetime.now().astimezone()
    if dedupe.should_log(str(entry["kind"]), str(row_key), fields or entry, when):
        _log(settings, entry)
        return True
    ctx["unchanged_rows"] = int(ctx.get("unchanged_rows") or 0) + 1
    return False
