"""The machine profile's file IO (part B of
docs/specs/2026-10-11-machine-resource-profile.md).

- `<state_dir>/machine-profile.json`: the versioned JSON snapshot
  machine_profile folds into. Atomic write (tmp + os.replace). A corrupt or
  wrong-version file does not lose the evidence: it is renamed to
  `machine-profile.json.bad` and the profile starts empty.
- `update(state_dir, now)`: the incremental fold - reads
  `machine-samples.jsonl`, folds only rows with `ts > cursor_ts`, advances
  the cursor, flushes the fold's closed-session queue to the
  `machine-sessions` ledger, rotates that ledger (90-day retention), saves.
  Idempotent: a second run on the same rows folds nothing.
- Size bound: if the serialized profile exceeds MAX_PROFILE_BYTES the save
  thins every reservoir (machine_profile.thin) until it fits - the
  per-bucket caps stay the statistical contract, this is the hard ceiling.

The raw samples ledger belongs to the sampler: this module READS it and
never rotates or rewrites it. Fail-soft throughout: a telemetry file that
cannot be read or written is a skipped update, never an exception.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from pathlib import Path

from agentflow_loop import ledgers, machine_profile

PROFILE_FILENAME = "machine-profile.json"
SAMPLES_NAME = "machine-samples"
SESSIONS_NAME = "machine-sessions"

#: The sessions ledger's own file - rotate() resolves it under state_dir
#: (the literal the test_registry_complete scan needs to find here).
SESSIONS_FILENAME = "machine-sessions.jsonl"
SESSIONS_RETENTION_DAYS = 90

#: Under the directive's 2 MB ceiling with headroom for the envelope.
MAX_PROFILE_BYTES = 1_900_000


def profile_path(state_dir) -> Path:
    return Path(state_dir) / PROFILE_FILENAME


def load(state_dir) -> dict:
    """The stored profile, or a fresh empty one. A file that is missing,
    unreadable, unparseable, not a dict or the wrong schema version yields
    empty(); a corrupt-but-present file is kept as PROFILE_FILENAME.bad
    before the empty profile replaces it - evidence is never silently
    destroyed."""
    path = profile_path(state_dir)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return machine_profile.empty()
    except (OSError, ValueError):
        data = None
    if isinstance(data, dict) and data.get("v") == machine_profile.SCHEMA_V:
        return machine_profile._coerce(data)
    try:
        os.replace(path, path.with_name(path.name + ".bad"))
    except OSError:
        pass                                            # nothing to quarantine
    return machine_profile.empty()


def save(state_dir, profile) -> bool:
    """Atomically write the profile, thinning reservoirs until the payload
    fits MAX_PROFILE_BYTES. False (never a raise) when the write fails."""
    try:
        text = _serialize(profile)
        guard = 0
        while len(text.encode("utf-8")) > MAX_PROFILE_BYTES and guard < 8:
            if not machine_profile.thin(profile):
                break
            text = _serialize(profile)
            guard += 1
        path = profile_path(state_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
        return True
    except (OSError, TypeError, ValueError):
        return False


def _serialize(profile) -> str:
    """Deterministic serialization: sorted keys + tight separators, so an
    idempotent update rewrites byte-identical content."""
    return json.dumps(profile, sort_keys=True, separators=(",", ":"))


def _sample_rows(state_dir):
    """Yield raw machine-samples records in file order, skipping malformed
    lines - the reader posture the raw ledger's own rotate() uses. The
    registry supplies the relpath; the sampler owns the file itself."""
    entry = ledgers.ledger(SAMPLES_NAME)
    try:
        text = (Path(state_dir) / entry.relpath).read_text(
            encoding="utf-8", errors="replace")
    except OSError:
        return
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            yield rec


def _flush_sessions(state_dir, profile) -> int:
    """Drain profile["closed"] to the machine-sessions ledger, one
    ledgers.append per record (envelope ts = the session's end, so the 90-day
    rotation ages sessions by when they closed). Records whose append fails
    stay queued for the next update."""
    queued = profile.get("closed") or []
    kept = []
    for rec in queued:
        end = machine_profile.parse_ts(rec.get("end"))
        row = ledgers.append(state_dir, SESSIONS_NAME, dict(rec), now=end)
        if row is None:
            kept.append(rec)
    flushed = len(queued) - len(kept)
    profile["closed"] = kept
    return flushed


def rotate_sessions(state_dir, now) -> dict:
    """Drop machine-sessions.jsonl lines older than the 90-day retention -
    the same atomic-rewrite posture as machine_sampler.rotate (corrupt lines
    drop, an unreadable file is a no-op)."""
    try:
        path = Path(state_dir) / SESSIONS_FILENAME
        cutoff = now - timedelta(days=SESSIONS_RETENTION_DAYS)
        kept, dropped = [], 0
        for line in path.read_text(encoding="utf-8",
                                   errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                ts = datetime.fromisoformat(json.loads(line).get("ts", ""))
            except (ValueError, AttributeError):
                dropped += 1
                continue
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=cutoff.tzinfo)
            if ts >= cutoff:
                kept.append(line)
            else:
                dropped += 1
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text("\n".join(kept) + ("\n" if kept else ""),
                       encoding="utf-8")
        os.replace(tmp, path)
        return {"kept": len(kept), "dropped": dropped}
    except (OSError, ValueError):
        return {}


def read_sessions(state_dir) -> list:
    """Every machine-sessions record (the report's per-game table input).
    A corrupt ledger (past the registry's malformed cap) reads empty - the
    report then shows no session rows rather than failing."""
    try:
        records, _bad = ledgers.read(state_dir, SESSIONS_NAME)
        return [r for r in records if isinstance(r, dict)]
    except Exception:                                                    # noqa: BLE001
        return []


def update(state_dir, now=None) -> dict:
    """The incremental fold: load, fold rows newer than cursor_ts, advance
    the cursor, flush closed sessions to the ledger, rotate the sessions
    ledger, save. Never raises; returns {"status", "folded", "sessions",
    "profile"} (status "ok" even when nothing was new)."""
    try:
        now = now or datetime.now().astimezone()
        profile = load(state_dir)
        cursor = machine_profile.parse_ts(profile.get("cursor_ts"))
        fresh = []
        for rec in _sample_rows(state_dir):
            ts = machine_profile.parse_ts(rec.get("ts"))
            if ts is None:
                continue
            if cursor is not None and ts <= cursor:
                continue
            fresh.append((ts, rec))
        if fresh:
            machine_profile.fold(profile, (rec for _ts, rec in fresh), now)
            newest = max(ts for ts, _rec in fresh)
            profile["cursor_ts"] = newest.isoformat()
        else:
            machine_profile.age(profile, now)
        queued = len(profile.get("closed") or [])
        sessions = _flush_sessions(state_dir, profile)
        rotate_sessions(state_dir, now)
        dirty = (bool(fresh) or sessions > 0
                 or len(profile["closed"]) != queued)
        if dirty or not profile_path(state_dir).exists():
            save(state_dir, profile)
        return {"status": "ok", "folded": len(fresh), "sessions": sessions,
                "profile": profile}
    except Exception:                                                    # noqa: BLE001
        return {"status": "error", "folded": 0, "sessions": 0,
                "profile": machine_profile.empty()}
