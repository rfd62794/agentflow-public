"""The deterministic mid: one global id every hub mints for the same mid-less record.

Relay lines minted before mids existed carry no `mid`; a hub admitting one used to mint
a fresh ULID every time, so a store reset or trim re-admitted the same line as brand-new
mail, and two hubs held it under different mids. The mid for a mid-less record is now a
function of the record itself - every install computes the same one and no relay rewrite
is needed for them to converge.

The shape keeps ULID ordering (readers compare `mid > cursor key` as strings): ten
Crockford chars of the record's `at` in milliseconds, sixteen of a content hash, then
the fixed `-legacy` suffix. The marker goes at the END - a fixed prefix such as
`legacy-` sorts above every ULID and the record would read as unread to every cursor
forever, and a cursor advanced onto it would hide genuinely newer mail. An `at` that
cannot be parsed encodes time 0, which sorts below every real cursor.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone

MID_SUFFIX = "-legacy"
_FIELDS = ("at", "from", "to", "text")


def content_alias(rec: dict) -> str:
    """The relay's dedup key for a mid-less line: `legacy-<sha1(at/from/to/text)>`.
    Delegates to mailbox_relay.key_of on just those four fields so the two never drift."""
    from .mailbox_relay import key_of          # lazy: mailbox_relay imports .mailbox
    return key_of({k: rec.get(k) for k in _FIELDS})


def _at_ms(rec: dict) -> int:
    """Milliseconds of the record's `at`, or 0 when it cannot be parsed - an unparsable
    stamp sorts below every cursor and can never flood readers."""
    try:
        stamp = datetime.fromisoformat(str(rec.get("at") or ""))
    except ValueError:
        return 0
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    try:
        return int(stamp.timestamp() * 1000)
    except (OverflowError, OSError):
        return 0


def deterministic_mid(rec: dict) -> str:
    """The mid every hub mints for this record: ten Crockford chars of the `at`
    milliseconds, sixteen of the first ten bytes of sha256 of the signed content
    (`at\\nfrom\\nto\\ntext`), then `-legacy`. Same record in, same mid out."""
    from directive_queue_mcp import ids
    raw = "\n".join(str(rec.get(k) or "") for k in _FIELDS)
    hashed = int.from_bytes(hashlib.sha256(raw.encode("utf-8")).digest()[:10], "big")
    return ids._encode(_at_ms(rec), 10) + ids._encode(hashed, 16) + MID_SUFFIX
