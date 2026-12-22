"""Doctor's replication-lag question, asked correctly (Mailbox_Relay_Churn_Directive).

The old row compared raw relay keys against `key_of` hub messages, and every mismatch
counted as "behind". Two artifacts inflated it into the thousands: a legacy line the
hub holds under a minted mid keys differently on the relay than in the store (the
replicator's `_keys_of` exists for exactly that), and any relay record older than the
hub's kept window can never be held at all - the store trimmed it. `behind` fixes
both: normalise each side, count only what the hub could still carry.
"""

from __future__ import annotations

from .mailbox import MAX_KEEP
from .mailbox_window import effective_floor, in_window


def behind(relay_status: dict, log_msgs: list[dict], keep: int = MAX_KEEP) -> int:
    """How many in-window relay records the hub genuinely lacks. `relay_status` is
    mailbox_relay.relay_status()'s answer (keys plus each key's `at`); a relay record
    with no `at` counts as in-window - absence of a timestamp never excuses it. Hub
    messages normalise through the replicator's `_keys_of`: own mid plus the legacy
    content hash, so a pre-mid line stored under a minted mid still matches.

    The floor is the replicator's own (effective_floor): the hub's oldest `at` only
    bounds once the store is full, and the relay's keep-th newest `at` bounds it by
    count - resurfaced old mail pinning the hub's min `at` no longer reads as lag."""
    from agentflow_loop import mailbox_replicate
    at_by_key = dict(relay_status.get("at_by_key") or {})
    for key in relay_status.get("keys") or ():
        at_by_key.setdefault(key, "")              # keys alone cannot prove out-of-window
    floor = effective_floor(log_msgs, ({"at": at} for at in at_by_key.values()), keep)
    have = set().union(*(mailbox_replicate._keys_of(m) for m in log_msgs))
    return sum(1 for key, at in at_by_key.items()
               if key not in have and in_window({"at": at}, floor))
