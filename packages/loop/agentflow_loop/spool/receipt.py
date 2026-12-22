"""Signed receiver receipts for spool transfers.

A receipt is a JSON object with these fields: ``transfer_id``, ``file_count``,
``bytes``, ``sha256_of_manifest``, ``verified``, ``missing``, ``mismatched``,
``extra``, ``receiver`` and ``at``. ``file_count`` and ``bytes`` describe the
manifest the receiver verified against; ``verified`` is true only when every
manifested file is present with the same bytes and sha256. Extra destination
files are reported but do not fail verification.

The mailbox form is exactly two lines: the marker line ``SPOOL-RECEIPT v1``
followed by one canonical JSON object. Canonical means sorted keys, no
insignificant whitespace and UTF-8 bytes. That object carries a hex
``signature`` field containing HMAC-SHA256 over the canonical JSON of the
receipt without the signature. The caller supplies the HMAC key to
:func:`to_mail_text` and :func:`from_mail_text`; this module never reads a key
from disk or the environment.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from .manifest import MANIFEST_NAME, Manifest, _hash_file, to_json as manifest_to_json

MAIL_MARKER = "SPOOL-RECEIPT v1"


class ReceiptError(ValueError):
    """A receipt or signed receipt mail body is malformed or unauthentic."""


@dataclass
class Receipt:
    """The receiver's verification report for one transfer."""

    transfer_id: str
    file_count: int
    bytes: int
    sha256_of_manifest: str
    verified: bool
    missing: list[str]
    mismatched: list[str]
    extra: list[str]
    receiver: str
    at: str


def _timestamp(now: datetime | None = None) -> str:
    value = now or datetime.now(timezone.utc)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _path_under(root: Path, relative: str) -> Path:
    return root.joinpath(*PurePosixPath(relative).parts)


def manifest_sha256(manifest: Manifest) -> str:
    """The sha256 of the manifest's canonical JSON bytes."""
    return hashlib.sha256(manifest_to_json(manifest).encode("utf-8")).hexdigest()


def verify(manifest: Manifest, root: str | Path, transfer_id: str = "",
           receiver: str = "local", at: datetime | None = None) -> Receipt:
    """Verify the payload under ``root`` against ``manifest``.

    Missing files, hash/size mismatches and extra files are reported in three
    separate sorted lists. Extra files never fail verification by themselves.
    """
    base = Path(root)
    missing: list[str] = []
    mismatched: list[str] = []
    matched = 0
    expected = {entry.path: entry for entry in manifest.entries}
    for entry in manifest.entries:
        path = _path_under(base, entry.path)
        if not path.is_file():
            missing.append(entry.path)
            continue
        if path.stat().st_size != entry.bytes or _hash_file(path) != entry.sha256:
            mismatched.append(entry.path)
            continue
        matched += 1
    actual = {
        path.relative_to(base).as_posix()
        for path in base.rglob("*")
        if path.is_file() and path.relative_to(base).as_posix() != MANIFEST_NAME
    } if base.is_dir() else set()
    extra = sorted(actual - set(expected))
    verified = not missing and not mismatched and matched == len(manifest.entries)
    return Receipt(
        transfer_id=transfer_id,
        file_count=len(manifest.entries),
        bytes=manifest.bytes,
        sha256_of_manifest=manifest_sha256(manifest),
        verified=verified,
        missing=sorted(missing),
        mismatched=sorted(mismatched),
        extra=extra,
        receiver=receiver,
        at=_timestamp(at),
    )


def to_dict(receipt: Receipt) -> dict:
    """The receipt JSON object without a signature."""
    return {
        "transfer_id": receipt.transfer_id,
        "file_count": receipt.file_count,
        "bytes": receipt.bytes,
        "sha256_of_manifest": receipt.sha256_of_manifest,
        "verified": receipt.verified,
        "missing": list(receipt.missing),
        "mismatched": list(receipt.mismatched),
        "extra": list(receipt.extra),
        "receiver": receipt.receiver,
        "at": receipt.at,
    }


def _canonical(data: dict) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _key_bytes(key: str | bytes) -> bytes:
    if isinstance(key, str):
        key = key.encode("utf-8")
    if not isinstance(key, bytes) or not key:
        raise ReceiptError("the receipt HMAC key must be a non-empty str or bytes")
    return key


def _signature(data: dict, key: str | bytes) -> str:
    return hmac.new(_key_bytes(key), _canonical(data), hashlib.sha256).hexdigest()


def to_mail_text(receipt: Receipt, key: str | bytes) -> str:
    """Return the two-line signed mailbox representation of ``receipt``."""
    data = to_dict(receipt)
    signed = dict(data, signature=_signature(data, key))
    body = json.dumps(signed, sort_keys=True, separators=(",", ":"))
    return f"{MAIL_MARKER}\n{body}"


def _string_list(value, field: str) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ReceiptError(f"receipt {field} must be a list of strings")
    return list(value)


def _from_dict(data: dict) -> Receipt:
    required = {"transfer_id", "file_count", "bytes", "sha256_of_manifest", "verified",
                "missing", "mismatched", "extra", "receiver", "at"}
    if not isinstance(data, dict) or any(field not in data for field in required):
        raise ReceiptError("receipt JSON is missing a required field")
    if not isinstance(data["verified"], bool):
        raise ReceiptError("receipt verified must be a boolean")
    if not isinstance(data["file_count"], int) or not isinstance(data["bytes"], int):
        raise ReceiptError("receipt file_count and bytes must be integers")
    return Receipt(
        transfer_id=str(data["transfer_id"]),
        file_count=data["file_count"],
        bytes=data["bytes"],
        sha256_of_manifest=str(data["sha256_of_manifest"]),
        verified=data["verified"],
        missing=_string_list(data["missing"], "missing"),
        mismatched=_string_list(data["mismatched"], "mismatched"),
        extra=_string_list(data["extra"], "extra"),
        receiver=str(data["receiver"]),
        at=str(data["at"]),
    )


def from_mail_text(text: str, key: str | bytes) -> Receipt:
    """Parse signed receipt mail and verify its HMAC before trusting it."""
    lines = text.splitlines()
    if len(lines) != 2 or lines[0] != MAIL_MARKER:
        raise ReceiptError("receipt mail must be SPOOL-RECEIPT v1 plus one JSON object")
    try:
        signed = json.loads(lines[1])
    except json.JSONDecodeError as exc:
        raise ReceiptError(f"receipt JSON is malformed: {exc}") from exc
    if not isinstance(signed, dict) or not isinstance(signed.get("signature"), str):
        raise ReceiptError("receipt JSON has no signature")
    signature = signed.pop("signature")
    expected = _signature(signed, key)
    if not hmac.compare_digest(signature, expected):
        raise ReceiptError("receipt signature does not match")
    return _from_dict(signed)
