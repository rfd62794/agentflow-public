"""Overflow storage for long mail: the part of a >MAX_TEXT message that does not fit on
one stored line. Store.send, relay_send and `mailbox read-overflow` all funnel through
this module, so the split point, the file layout and the verification live in one place.

Layout, one directory per road:

- hub:   <store's dir>/mailbox-overflow/<mid>.txt    (a sibling of the store file)
- relay: relay/overflow/<mid>.txt                    (committed in the same branch commit
                                                      as its message line)

The wire/stored shape is the unsigned ref `{"sha256": hex, "length": chars}` on the
message. "Unsigned" is not a gap: the signed `text` stays the 3500-char head, so legacy
signatures verify unchanged, and the full body is verified by length+sha256 at
read-overflow time. A sender's ref is honest by construction (it is computed from the
text it shipped); a hostile or corrupted file is caught by check() before a byte of it
is printed.
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from pathlib import Path

MAX_TEXT = 4000            # the stored-line cap - mailbox.MAX_TEXT's value, on purpose
MAX_BODY = 100_000         # the send-side cap for the FULL text (head + overflow)
HEAD_CHARS = 3500          # the visible head of an overflowing message
DIRNAME = "mailbox-overflow"        # hub-side sibling dir of mailbox.jsonl
RELAY_DIR = "relay/overflow"        # branch-side directory

# A storable mid is '<ULID>-<install>': the ULID prefix is mailbox_mid's pattern, and the
# suffix is restricted to path-safe characters so a mid with "/" or "\" in it can never
# reach the filesystem as part of a filename.
_MID_RE = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}-[0-9A-Za-z._-]{1,64}$")


class OverflowError_(ValueError):
    """A stored overflow body failed verification, or `mid` is not storable - the
    trailing underscore keeps it from shadowing the builtin OverflowError."""


def ref(text: str) -> dict:
    """The unsigned ref a stored line carries: sha256 and char length of the FULL text."""
    return {"sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(), "length": len(text)}


def split(text: str, head_chars: int = HEAD_CHARS) -> tuple[str, dict | None]:
    """(head, ref). Text that fits MAX_TEXT round-trips unchanged with a None ref; longer
    text splits at head_chars and the ref describes the WHOLE text, not just the tail."""
    if len(text) <= MAX_TEXT:
        return text, None
    return text[:head_chars], ref(text)


def _path(dir_: Path | str, mid: str) -> Path:
    """<dir>/<mid>.txt with the mid shape enforced at the one place a caller-supplied id
    becomes a path - this is what makes a `mid` containing "../" or a backslash fail
    loudly instead of traversing out of the overflow directory."""
    if not isinstance(mid, str) or not _MID_RE.match(mid):
        raise OverflowError_(f"mid is not '<ULID>-<install>': {mid!r}")
    return Path(dir_) / f"{mid}.txt"


def store(dir_: Path | str, mid: str, full_text: str) -> Path:
    """Write full_text to <dir>/<mid>.txt atomically (a temp file then os.replace, the
    same pattern Store uses for its own JSONL) as UTF-8 without BOM."""
    path = _path(dir_, mid)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".overflow-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(full_text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def relay_path(mid: str) -> str:
    """The POSIX path the same body lands at on the relay branch; the mid check runs
    through _path so a bad mid fails identically on both roads."""
    _path(".", mid)
    return f"{RELAY_DIR}/{mid}.txt"


def check(text: str, ref_: dict, mid: str) -> str:
    """The load-time verification, separate from the read so a caller holding relay
    bytes can verify them without anything ever touching disk."""
    if len(text) != ref_.get("length"):
        raise OverflowError_(
            f"overflow text for {mid} is {len(text)} chars, ref says {ref_.get('length')}")
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    if digest != ref_.get("sha256"):
        raise OverflowError_(f"overflow text for {mid} fails its sha256")
    return text


def load(dir_: Path | str, mid: str, ref_: dict) -> str:
    """Read <dir>/<mid>.txt and verify it against `ref` - a length or hash mismatch, or
    a mid that is not a storable id, raises OverflowError_, never a silent half-read.
    utf-8-sig tolerates a stray BOM; store() never writes one."""
    text = _path(dir_, mid).read_text(encoding="utf-8-sig")
    return check(text, ref_, mid)
