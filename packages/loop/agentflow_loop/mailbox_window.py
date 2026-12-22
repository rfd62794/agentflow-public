"""The hub's kept window: which relay records a replicating hub could still hold
(Mailbox_Relay_Churn_Directive).

A hub's store trims itself to its newest `keep` messages, but the relay branch keeps
every line forever - so a replicator comparing "relay keys the hub lacks" sees every
trimmed line as undelivered and re-admits it, evicting newer mail each round (measured
on the laptop hub 2026-10-09: ~1000 fresh ids burned in 3 minutes). The fix is a floor:
the hub cannot be holding anything older than its oldest kept `at`, so a relay record
older than that is out of window and must never be admitted - it is remembered in the
same refused-file a permanent refusal lands in. Pure functions, no I/O; a sibling of
directive_queue_mcp/mailbox_window.py (read-time paging), same name because it answers
the same question for the other side of the sync.
"""

from __future__ import annotations


def window_floor(hub_msgs) -> str:
    """The oldest `at` among the hub's kept messages - the floor under which a relay
    record cannot still be held. "" when no message carries a parseable `at`
    (an empty or legacy hub), meaning no floor: everything counts as in-window."""
    return min((str(m.get("at") or "") for m in hub_msgs if m.get("at")), default="")


def in_window(rec: dict, floor: str) -> bool:
    """Whether a relay record could still live inside the hub's window: False only when
    its `at` is older than the floor. ISO `at` strings compare lexically, and a record
    with no `at` is treated as in window - it cannot be proven stale."""
    at = str(rec.get("at") or "")
    return not floor or not at or at >= floor


def relay_floor(records, keep: int) -> str:
    """The `at` of the keep-th newest unique relay record - the count bound on the
    window. The hub keeps `keep` messages by position, so no more than the newest
    `keep` relay records can live there whatever the hub's own oldest `at` says;
    "" when the relay carries fewer than `keep` dated records (nothing to bound)."""
    ats = sorted((str(r.get("at") or "") for r in records if r.get("at")), reverse=True)
    return ats[keep - 1] if 0 < keep <= len(ats) else ""


def effective_floor(hub_msgs, relay_records, keep: int) -> str:
    """The floor the replicator really admits against, for reuse by doctor's lag
    count (Mailbox_Lag_And_Health): the hub's own oldest `at` once the store has
    filled (a hub under `keep` trimmed nothing, so its floor excuses nothing),
    bounded by the relay's count floor - whichever is newer wins."""
    return max(window_floor(hub_msgs) if len(hub_msgs) >= keep else "",
               relay_floor(relay_records, keep))
