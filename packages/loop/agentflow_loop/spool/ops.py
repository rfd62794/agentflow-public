"""Spool transfer operations and their on-disk state.

One spool root uses this layout::

    <spool>/<transfer-id>/payload/...       payload files
    <spool>/<transfer-id>/manifest.json     beside the payload directory
    <spool>/<transfer-id>.transfer.json     transfer state

State files are small canonical JSON objects. Their ``status`` is one of
``queued``, ``shipping``, ``awaiting-receipt`` or ``verified``; ``status()``
derives ``stuck`` at read time when ``lease_until`` is in the past and no
verified receipt has landed. They also carry the manifest byte/file counts and
hash, completion timestamps and ``rate_bps`` for doctor's last-transfer row.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .manifest import MANIFEST_NAME, build as build_manifest, from_json as manifest_from_json, to_json as manifest_to_json
from .receipt import Receipt, to_dict as receipt_to_dict, verify as verify_payload
from .transport import LocalDirTransport, Transport

STATUSES = ("queued", "shipping", "awaiting-receipt", "verified", "stuck")
_STATE_SUFFIX = ".transfer.json"
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class SpoolError(ValueError):
    """A spool argument, transfer layout or state file is malformed."""


def _validate_transfer_id(transfer_id: str) -> str:
    if not isinstance(transfer_id, str) or not _ID_RE.match(transfer_id):
        raise SpoolError("transfer_id must be 1-128 letters, digits, '.', '_' or '-'")
    return transfer_id


def _now(clock=None) -> datetime:
    value = clock() if callable(clock) else clock
    if value is None:
        return datetime.now(timezone.utc)
    if not isinstance(value, datetime):
        raise SpoolError("clock must return a datetime")
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_ts(value) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def transfer_dir(spool_root: str | Path, transfer_id: str) -> Path:
    """The local directory holding one transfer's payload and manifest."""
    return Path(spool_root) / _validate_transfer_id(transfer_id)


def payload_dir(spool_root: str | Path, transfer_id: str) -> Path:
    """The payload directory inside one transfer directory."""
    return transfer_dir(spool_root, transfer_id) / "payload"


def state_path(spool_root: str | Path, transfer_id: str) -> Path:
    """The state-file path for one transfer id."""
    return Path(spool_root) / f"{_validate_transfer_id(transfer_id)}{_STATE_SUFFIX}"


def _join_endpoint(root: str | Path, transfer_id: str) -> str:
    text = str(root).rstrip("/\\")
    if not text:
        raise SpoolError("a transfer endpoint root may not be empty")
    return f"{text}/{transfer_id}"


def _write_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    tmp.replace(path)


def _read_state(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _base_state(transfer_id: str, status: str, now: datetime, lease_seconds: int,
                direction: str, endpoint: str, existing: dict | None = None) -> dict:
    prior = existing or {}
    return {
        "version": 1,
        "transfer_id": transfer_id,
        "status": status,
        "direction": direction,
        "endpoint": endpoint,
        "created_at": str(prior.get("created_at") or _iso(now)),
        "updated_at": _iso(now),
        "lease_until": _iso(now + timedelta(seconds=lease_seconds)),
        "file_count": int(prior.get("file_count") or 0),
        "bytes": int(prior.get("bytes") or 0),
        "sha256_of_manifest": str(prior.get("sha256_of_manifest") or ""),
        "rate_bps": float(prior.get("rate_bps") or 0.0),
    }


def ship(spool_root: str | Path, transfer_id: str, destination_root: str | Path,
         transport: Transport | None = None, *, lease_seconds: int = 3600,
         clock=None) -> dict:
    """Manifest and push the local transfer ``transfer_id`` to a receiver spool.

    Shipping the same id again is a no-op once its state is verified. Before
    that point a ship call is a retry: the transport's file-level resume makes
    already-copied files cheap skips.
    """
    root = Path(spool_root)
    transfer_id = _validate_transfer_id(transfer_id)
    if lease_seconds <= 0:
        raise SpoolError("lease_seconds must be positive")
    local_dir = transfer_dir(root, transfer_id)
    payload = local_dir / "payload"
    path = state_path(root, transfer_id)
    existing = _read_state(path)
    if existing and existing.get("status") == "verified":
        result = dict(existing)
        result["noop"] = True
        return result
    if not payload.is_dir():
        raise SpoolError(f"payload directory {payload} does not exist")

    clock_now = _now(clock)
    endpoint = _join_endpoint(destination_root, transfer_id)
    state = _base_state(transfer_id, "queued", clock_now, lease_seconds, "ship", endpoint, existing)
    _write_state(path, state)

    manifest = build_manifest(payload, now=clock_now)
    manifest_text = manifest_to_json(manifest)
    (local_dir / MANIFEST_NAME).write_text(manifest_text, encoding="utf-8")
    digest = hashlib.sha256(manifest_text.encode("utf-8")).hexdigest()

    state.update(status="shipping", file_count=len(manifest.entries), bytes=manifest.bytes,
                 sha256_of_manifest=digest, updated_at=_iso(clock_now))
    _write_state(path, state)

    mover = transport or LocalDirTransport()
    started = time.monotonic()
    copied = mover.push(local_dir, endpoint)
    duration = max(time.monotonic() - started, 0.000001)
    state.update(status="awaiting-receipt", updated_at=_iso(clock_now),
                 finished_at=_iso(clock_now), copied_files=len(copied),
                 rate_bps=round(manifest.bytes / duration, 3))
    _write_state(path, state)
    return dict(state)


def fetch(spool_root: str | Path, transfer_id: str, source_root: str | Path,
          transport: Transport | None = None, *, lease_seconds: int = 3600,
          clock=None) -> dict:
    """Pull one transfer directory from another spool into this one."""
    root = Path(spool_root)
    transfer_id = _validate_transfer_id(transfer_id)
    if lease_seconds <= 0:
        raise SpoolError("lease_seconds must be positive")
    path = state_path(root, transfer_id)
    existing = _read_state(path)
    if existing and existing.get("status") == "verified":
        result = dict(existing)
        result["noop"] = True
        return result

    clock_now = _now(clock)
    endpoint = _join_endpoint(source_root, transfer_id)
    state = _base_state(transfer_id, "queued", clock_now, lease_seconds, "fetch", endpoint, existing)
    _write_state(path, state)
    state["status"] = "shipping"
    state["updated_at"] = _iso(clock_now)
    _write_state(path, state)

    mover = transport or LocalDirTransport()
    started = time.monotonic()
    copied = mover.pull(endpoint, transfer_dir(root, transfer_id))
    duration = max(time.monotonic() - started, 0.000001)
    manifest_file = transfer_dir(root, transfer_id) / MANIFEST_NAME
    try:
        manifest = manifest_from_json(manifest_file.read_text(encoding="utf-8"))
    except OSError as exc:
        raise SpoolError(f"fetched transfer has no readable manifest: {exc}") from exc
    digest = hashlib.sha256(manifest_to_json(manifest).encode("utf-8")).hexdigest()
    state.update(status="awaiting-receipt", updated_at=_iso(clock_now),
                 finished_at=_iso(clock_now), copied_files=len(copied),
                 file_count=len(manifest.entries), bytes=manifest.bytes,
                 sha256_of_manifest=digest,
                 rate_bps=round(manifest.bytes / duration, 3))
    _write_state(path, state)
    return dict(state)


def verify(spool_root: str | Path, transfer_id: str, *, receiver: str = "local",
           clock=None) -> Receipt:
    """Verify the local payload and record the receiver's receipt in state."""
    root = Path(spool_root)
    transfer_id = _validate_transfer_id(transfer_id)
    local_dir = transfer_dir(root, transfer_id)
    manifest_file = local_dir / MANIFEST_NAME
    try:
        manifest = manifest_from_json(manifest_file.read_text(encoding="utf-8"))
    except OSError as exc:
        raise SpoolError(f"transfer {transfer_id} has no readable manifest: {exc}") from exc
    clock_now = _now(clock)
    receipt = verify_payload(manifest, local_dir / "payload", transfer_id,
                             receiver=receiver, at=clock_now)

    path = state_path(root, transfer_id)
    state = _read_state(path) or _base_state(transfer_id, "awaiting-receipt", clock_now,
                                             3600, "verify", str(local_dir))
    state.update(file_count=receipt.file_count, bytes=receipt.bytes,
                 sha256_of_manifest=receipt.sha256_of_manifest,
                 updated_at=_iso(clock_now), receipt=receipt_to_dict(receipt))
    if receipt.verified:
        state["status"] = "verified"
        state["verified_at"] = _iso(clock_now)
    else:
        state["status"] = "awaiting-receipt"
        state.pop("verified_at", None)
    _write_state(path, state)
    return receipt


def status(spool_root: str | Path, *, clock=None) -> list[dict]:
    """Read every ``*.transfer.json`` state file, deriving expired leases as stuck."""
    root = Path(spool_root)
    if not root.is_dir():
        return []
    now = _now(clock)
    rows: list[dict] = []
    for path in sorted(root.glob(f"*{_STATE_SUFFIX}")):
        row = _read_state(path)
        if row is None:
            continue
        transfer_id = str(row.get("transfer_id") or path.name[:-len(_STATE_SUFFIX)])
        row["transfer_id"] = transfer_id
        lease_until = _parse_ts(row.get("lease_until"))
        if lease_until is not None and lease_until < now and row.get("status") != "verified":
            row["status"] = "stuck"
        rows.append(row)
    return sorted(rows, key=lambda row: str(row.get("transfer_id") or ""))
