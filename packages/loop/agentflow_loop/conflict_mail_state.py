"""The publish-reconcile conflict mailer's persistent state (Mailbox_History_And_Backlog).

maybe_reconcile used to dedupe its conflict mail with an in-memory
seen["conflict"] dict keyed org:rfd - it forgot on every restart and mailed
whatever the newest beat felt like (devin-tower-overseer sent 12 near-identical
conflict mails for one unchanged state, 2026-10-08). This module is the record
that ends that: one JSON file under state_dir holding the conflict tuple that
was last mailed ({org, upstream, detail_hash, at}). The mailer asks
already_mailed() before sending - same tuple, no mail - and calls record()
after a send actually left. take() clears the record when the conflict is
resolved, so the resolution fyi goes out once and a fresh conflict mails fresh.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

FILE = "rfd-publish-conflict.json"

#: the mailbox topic every conflict and resolved mail carries, so a reader's
#: topic collapse shows only the newest state of the conflict thread.
TOPIC = "publish-reconcile-conflict"


def _path(state_dir) -> Path:
    return Path(state_dir) / FILE


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def state_of(org: str, upstream: str, detail: str, *, at: str | None = None) -> dict:
    """The tuple one conflict mails once: the two remotes' shas and a hash of the
    merge-conflict detail (paths differ across runs; the hash keeps the record
    stable in size while still noticing a changed conflict)."""
    return {"org": str(org or ""), "upstream": str(upstream or ""),
            "detail_hash": hashlib.sha256(str(detail or "").encode()).hexdigest()[:16],
            "at": at or _now()}


def load(state_dir) -> dict | None:
    """The recorded conflict state, or None when the file is absent or corrupt -
    a missing record means 'mail it', never 'it was never mailed'."""
    try:
        data = json.loads(_path(state_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and "org" in data else None


def same(a: dict | None, b: dict | None) -> bool:
    """Two conflict states are the same when their org sha, upstream sha and
    detail hash all match - the `at` stamp is a when, not a what."""
    if not a or not b:
        return False
    return (a.get("org"), a.get("upstream"), a.get("detail_hash")) \
        == (b.get("org"), b.get("upstream"), b.get("detail_hash"))


def already_mailed(state_dir, state: dict) -> bool:
    """True when this exact conflict tuple is the one the last mail described."""
    return same(load(state_dir), state)


def record(state_dir, state: dict) -> None:
    """Atomically write the mailed conflict state (temp file + os.replace, the
    same discipline as the mailbox cursor)."""
    path = _path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.stem + ".",
                              suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(state))
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def take(state_dir) -> dict | None:
    """Remove the recorded conflict state and return it (None when there was
    none): called once the conflict is resolved, so the resolution fyi knows
    whether there is anything to resolve-announce and the record cannot fire
    twice."""
    path = _path(state_dir)
    state = load(state_dir)
    try:
        path.unlink()
    except OSError:
        pass
    return state
