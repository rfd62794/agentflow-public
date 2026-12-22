"""The `mail-sync:` doctor block: per transport, the last successful carry and
the backlog depth (Mailbox_Peer_Replication_Directive).

The transport matrix (mailbox_peer_transports) calls `record_carry` after every
send/read attempt, `note_pending` when a send reached only the local store, and
`note_round` after each replicator round (a clean round publishes everything the
store held, so it clears the pending list). All of it lands in
`<state_dir>/mail-sync.json`:

  {"transports": {"local": {"last_ok", "carries", "last_error", "failures"},
                  "relay": {...}, "hub": {...}, "fastpath:<peer>": {...},
                  "spool": {...}},
   "pending": [mid, ...]}

`rows()` renders doctor's `(ok, text)` pair: red ONLY when mail is waiting
(pending non-empty) AND no transport other than `local` has carried anything
inside `stale_min` (default 30; `[mailbox.replication] stale_min`). Every call
fails soft - health bookkeeping never breaks a send, a read or a round.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

FILE = "mail-sync.json"
DEFAULT_STALE_MIN = 30
PENDING_KEEP = 500


def _load(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)


def _write(state_dir, fn) -> None:
    """Read-modify-write the sync file; never raises (a health write must not
    break the send or the round it describes)."""
    if not state_dir:
        return
    path = Path(state_dir) / FILE
    try:
        data = _load(path)
        fn(data)
        _save(path, data)
    except OSError:
        pass


def _iso(now) -> str:
    return (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")


def record_carry(state_dir, name: str, ok: bool = True, error: str = "",
                 now=None) -> None:
    """One transport's carry attempt: on success last_ok/carries advance; on
    failure last_error/failures do."""

    def fn(data: dict) -> None:
        t = data.setdefault("transports", {}).setdefault(name, {})
        if ok:
            t["last_ok"] = _iso(now)
            t["carries"] = int(t.get("carries") or 0) + 1
            t["last_error"] = ""
        else:
            t["last_error"] = str(error)[:200]
            t["failures"] = int(t.get("failures") or 0) + 1

    _write(state_dir, fn)


def note_pending(state_dir, mid: str, now=None) -> None:
    """A mid that reached only the local store - the backlog the mesh owes."""

    def fn(data: dict) -> None:
        pending = [m for m in data.get("pending") or [] if m]
        if mid and mid not in pending:
            pending.append(mid)
        data["pending"] = pending[-PENDING_KEEP:]

    _write(state_dir, fn)


def note_round(state_dir, ok: bool, outbox: int = 0, now=None) -> None:
    """A replicator round's outcome: a clean round publishes every record the
    local store held, so the pending list clears; `outbox` is the store depth."""

    def fn(data: dict) -> None:
        data["last_round"] = _iso(now)
        data["outbox"] = int(outbox or 0)
        if ok:
            data["last_round_ok"] = _iso(now)
            data["pending"] = []

    _write(state_dir, fn)


def stale_minutes(block: dict | None) -> float:
    rep = (block or {}).get("replication")
    try:
        return float(rep.get("stale_min")) if isinstance(rep, dict) \
            and rep.get("stale_min") is not None else DEFAULT_STALE_MIN
    except (TypeError, ValueError):
        return DEFAULT_STALE_MIN


def _age_s(at, now) -> float | None:
    try:
        then = datetime.fromisoformat(str(at))
        if then.tzinfo is None:
            then = then.replace(tzinfo=timezone.utc)
        return (now - then).total_seconds()
    except (TypeError, ValueError):
        return None


def _ago(at, now) -> str:
    age = _age_s(at, now)
    if age is None:
        return "never"
    return "just now" if age < 60 else f"{int(age // 60)}min ago"


def rows(state_dir, block: dict | None = None, now=None) -> list[tuple[bool, str]]:
    """Doctor rows for the sync mesh: one summary row, plus one per transport.
    The summary is red only when pending mail exists and every non-local
    transport's last carry is older than stale_min (or absent)."""
    if not state_dir:
        return []
    data = _load(Path(state_dir) / FILE)
    if not data:
        return []
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    transports = data.get("transports") or {}
    pending = [m for m in data.get("pending") or [] if m]
    limit = stale_minutes(block) * 60
    nonlocal_ages = [a for n, t in transports.items() if n != "local"
                     for a in (_age_s(t.get("last_ok"), now),) if a is not None]
    fresh = [a for a in nonlocal_ages if a <= limit]
    stuck = bool(pending) and not fresh
    out: list[tuple[bool, str]] = []
    if stuck:
        out.append((False, f"mail-sync: {len(pending)} message(s) in the local "
                           f"store carried nowhere for over {int(limit // 60)}min - "
                           "no transport is live"))
    else:
        out.append((True, f"mail-sync: backlog {len(pending)}"
                          + (f", last round {_ago(data.get('last_round'), now)}"
                             if data.get("last_round") else "")))
    for name in sorted(transports):
        t = transports[name]
        detail = f"mail-sync {name}: last carry {_ago(t.get('last_ok'), now)}"
        if t.get("last_error"):
            detail += f", last error: {str(t['last_error'])[:80]}"
        out.append((not (stuck and name != "local" and not t.get("last_ok")), detail))
    return out
