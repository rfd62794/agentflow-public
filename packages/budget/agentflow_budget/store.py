"""The state file: <state_dir>/budget.json. The caller passes the path."""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path

SCHEMA = 4

_REPLACE_RETRIES = 5
_REPLACE_BACKOFF_S = 0.05   # 50ms, 100ms, 150ms, 200ms, 250ms - ~750ms worst case

# v1 stored usage rows as [ts, units] pairs, losing model/session/kind; v2 rows
# lack v3's lineage (source, parent_id, work_id, parent_confidence). Either way the
# usages are dropped and re-scanned from transcripts - retention is bounded, so the
# rescan is cheap - and the scan offsets in "files" and the dedupe ids in "seen" go
# too, or the re-scan would read nothing back. v3->v4 keeps them: the rows already
# carry the current shape (v4 only adds the "context" ledger, which is absent in v3
# and fills as new turns are scanned), and dropping usages would leave read-only
# loads - the spend rollup, which never rescans - with no Claude rows at all.
_RESCAN_DROPS = ("usages", "files", "seen", "context")
_RESCAN_BELOW = 3


def load(path) -> dict:
    """Missing or bad JSON -> {}. An older state migrates to the current schema in place."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    try:
        v = int(data.get("v") or 1)
    except (TypeError, ValueError):
        v = 1
    if v < SCHEMA:
        if v < _RESCAN_BELOW:
            for key in _RESCAN_DROPS:
                data.pop(key, None)
        data["v"] = SCHEMA
    return data


def save(path, state) -> None:
    """Write a unique <path>.<random>.tmp, then os.replace. Stamps the current schema
    version so a state dict that never carried one is not mistaken for v1 on the next
    load.

    Several independent processes (pulse tick, overseer/specialists beats, the MCP
    server, a dispatch's admission check) may call this for the same path within the
    same few seconds; each gets its own tmp name, so their os.replace calls can never
    race on a shared name (a fixed <path>.tmp made the second replacer see WinError 2
    - the first had already renamed it away). os.replace onto a destination another
    process is mid-replacing can still raise WinError 5 (PermissionError) on Windows.
    Retried briefly - a caller that still fails after this either hit a real lock
    (antivirus, a held handle) or a genuinely pathological pile-up, and every existing
    caller already treats a save failure as non-fatal (see tick.budget_gates)."""
    if isinstance(state, dict):
        state["v"] = SCHEMA
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(state, indent=2, sort_keys=True, default=str))
    except Exception:
        Path(tmp).unlink(missing_ok=True)
        raise
    for attempt in range(_REPLACE_RETRIES):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == _REPLACE_RETRIES - 1:
                raise
            time.sleep(_REPLACE_BACKOFF_S * (attempt + 1))
