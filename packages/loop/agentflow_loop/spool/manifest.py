"""The spool manifest format.

A manifest is one canonical JSON object::

    {"bytes": 12, "created_at": "2026-10-13T00:00:00Z",
     "files": [{"bytes": 12, "path": "clip/input.bin", "sha256": "..."}],
     "version": 1}

``files`` is sorted by POSIX-style relative path and the JSON writer uses sorted
keys with no whitespace, so the same payload always has the same manifest bytes
(and therefore the same sha256). Paths must be relative POSIX paths: absolute
paths, drive paths, backslashes and ``..`` components are rejected when a
manifest is built or loaded. ``created_at`` is an ISO-8601 UTC timestamp and
``bytes`` is the sum of the file sizes. File hashes are read in 1 MiB chunks so
large recordings never have to fit in memory.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

CHUNK_SIZE = 1024 * 1024
MANIFEST_NAME = "manifest.json"
_VERSION = 1
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_DRIVE_RE = re.compile(r"^[A-Za-z]:$")


class ManifestError(ValueError):
    """A manifest or one of its paths is malformed."""


def validate_relative_path(path: str) -> str:
    """Return ``path`` when it is a safe relative POSIX path, else raise."""
    if not isinstance(path, str) or not path or path == ".":
        raise ManifestError("manifest paths must be non-empty relative paths")
    if "\x00" in path:
        raise ManifestError("manifest paths may not contain NUL")
    if "\\" in path:
        raise ManifestError(f"manifest path {path!r} is not POSIX style")
    pure = PurePosixPath(path)
    if pure.is_absolute() or (pure.parts and _DRIVE_RE.match(pure.parts[0])):
        raise ManifestError(f"manifest path {path!r} is absolute")
    if ".." in pure.parts:
        raise ManifestError(f"manifest path {path!r} contains '..'")
    return path


@dataclass(frozen=True)
class ManifestEntry:
    """One payload file: relative POSIX path, byte count and sha256."""

    path: str
    bytes: int
    sha256: str

    def __post_init__(self) -> None:
        validate_relative_path(self.path)
        if not isinstance(self.bytes, int) or self.bytes < 0:
            raise ManifestError(f"manifest entry {self.path!r} has a bad byte count")
        digest = self.sha256.lower()
        if not _SHA256_RE.match(digest):
            raise ManifestError(f"manifest entry {self.path!r} has a bad sha256")
        object.__setattr__(self, "sha256", digest)


@dataclass(frozen=True)
class Manifest:
    """A sorted set of manifest entries plus its creation timestamp.

    ``bytes`` is derived from the entries rather than trusted independently;
    the serialized form carries it as a consistency check for readers.
    """

    entries: tuple[ManifestEntry, ...]
    created_at: str

    def __post_init__(self) -> None:
        entries = tuple(self.entries)
        if any(not isinstance(entry, ManifestEntry) for entry in entries):
            raise ManifestError("manifest entries must be ManifestEntry objects")
        paths = [entry.path for entry in entries]
        if len(paths) != len(set(paths)):
            raise ManifestError("manifest contains duplicate paths")
        object.__setattr__(self, "entries", tuple(sorted(entries, key=lambda e: e.path)))
        if not isinstance(self.created_at, str) or not self.created_at:
            raise ManifestError("manifest created_at must be a non-empty timestamp")

    @property
    def bytes(self) -> int:
        """Total payload bytes."""
        return sum(entry.bytes for entry in self.entries)

    @property
    def file_count(self) -> int:
        """Number of payload files."""
        return len(self.entries)

    def to_json(self) -> str:
        """The canonical JSON text for this manifest."""
        return to_json(self)


def _timestamp(now: datetime | None = None) -> str:
    value = now or datetime.now(timezone.utc)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def build(root: str | Path, *, now: datetime | None = None) -> Manifest:
    """Build a manifest for every regular file under ``root``.

    A top-level ``manifest.json`` is never part of the payload. That lets a
    sender rebuild a manifest beside an already-staged payload without the
    previous manifest changing the next manifest's hash.
    """
    base = Path(root)
    entries: list[ManifestEntry] = []
    files = [path for path in base.rglob("*") if path.is_file()]
    for path in sorted(files, key=lambda p: p.relative_to(base).as_posix()):
        relative = path.relative_to(base).as_posix()
        if relative == MANIFEST_NAME:
            continue
        entries.append(ManifestEntry(relative, path.stat().st_size, _hash_file(path)))
    return Manifest(tuple(entries), _timestamp(now))


def to_json(manifest: Manifest) -> str:
    """Serialize ``manifest`` in the canonical, stable-hash JSON form."""
    data = {
        "version": _VERSION,
        "created_at": manifest.created_at,
        "bytes": manifest.bytes,
        "files": [
            {"path": entry.path, "bytes": entry.bytes, "sha256": entry.sha256}
            for entry in manifest.entries
        ],
    }
    return json.dumps(data, sort_keys=True, separators=(",", ":"))


def from_json(text: str | bytes) -> Manifest:
    """Parse and validate canonical manifest JSON.

    Validation is deliberately strict where it affects verification: the file
    list must be a list of well-shaped entries, duplicate paths are refused,
    and the recorded total byte count must match the entries.
    """
    try:
        data = json.loads(text)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ManifestError(f"manifest is not valid JSON: {exc}") from exc
    if not isinstance(data, dict) or data.get("version") != _VERSION:
        raise ManifestError("manifest version must be 1")
    files = data.get("files")
    if not isinstance(files, list):
        raise ManifestError("manifest files must be a list")
    entries = []
    for row in files:
        if not isinstance(row, dict):
            raise ManifestError("manifest file entries must be objects")
        try:
            entries.append(ManifestEntry(row.get("path"), row.get("bytes"), row.get("sha256")))
        except TypeError as exc:
            raise ManifestError(f"manifest file entry is malformed: {exc}") from exc
    created_at = data.get("created_at")
    manifest = Manifest(tuple(entries), created_at)
    if data.get("bytes") != manifest.bytes:
        raise ManifestError("manifest total bytes do not match its files")
    return manifest
