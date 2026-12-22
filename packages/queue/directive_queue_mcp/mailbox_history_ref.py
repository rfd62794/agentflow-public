"""The read side of the mailbox history digest (Mailbox_History_Digest).

agentflow_loop.mailbox_history keeps one rolling digest file per recipient on
the hub (<state dir>/mailbox-history/<name>.json), refreshed by the manager's
loop slot while that recipient's unread is over Retention.unread_soft; the hub
serves it at GET /history/<name>. A queue reader cannot see the hub's state
dir, so mailbox_read reaches it the way it already reaches the hub -
mailbox_client.request - and garnishes the reply:

- mode="digest" serves the stored file itself as "history" when it exists;
- a plain read with unread over the soft limit gains "history_digest" - a
  reference plus counts, never the file - and a one-line hint;
- the first-read guard carries the same history_digest ref when the file exists.

Below the soft limit, or with no file to point at, the reply is byte-identical
to before. A digest fetch that fails is nothing - it can never break a read.
"""

from __future__ import annotations

from directive_queue_mcp import mailbox_client

#: mailbox_manager.Retention.unread_soft, restated so a queue-only install
#: (no agentflow_loop) still has a bound.
DEFAULT_UNREAD_SOFT = 30


def unread_soft(block: dict | None) -> int:
    """`[mailbox] manager unread_soft` on this reader's own install, else the
    Retention default - the same boundary the hub's backlog warning fires at."""
    try:
        return int(((block or {}).get("manager") or {}).get("unread_soft"))
    except (TypeError, ValueError):
        return DEFAULT_UNREAD_SOFT


def fetch(s) -> dict | None:
    """The reader's stored digest file (GET /history/<agent> on the first
    answering hub), or None: no hub/token/agent, no file, or any failure."""
    if not s.hubs or not s.token_file or not s.agent:
        return None
    try:
        answer, _ = mailbox_client.request(
            s.hubs, mailbox_client.token(s.token_file), "GET", f"/history/{s.agent}")
    except Exception:                                                # noqa: BLE001
        return None
    hist = answer.get("history") if isinstance(answer, dict) else None
    return hist if isinstance(hist, dict) else None


def _ref(name: str, hist: dict, unread: int, soft: int) -> dict:
    """A path-plus-counts reference to the stored digest, never the file."""
    return {"ref": f"/history/{name}", "through_seq": hist.get("through_seq"),
            "updated_at": hist.get("updated_at"),
            "needs_action": len(hist.get("needs_action") or []),
            "unread": unread,
            "hint": f"unread over the {soft} soft limit - the rolling history "
                    f"digest catches up in one read: mailbox_read(mode='digest')"}


def garnish(s, out: dict, extra: dict, *, mode: str, first: bool) -> dict:
    """What mailbox_read adds to today's reply for the stored digest. {} means
    the reply is byte-identical: no file, a view that is neither digest nor the
    first-read guard, or unread at or under the soft limit."""
    hist = fetch(s)
    if not hist:
        return {}
    if mode == "digest":
        return {"history": hist}
    if first:
        return {"history_digest": _ref(s.agent, hist, 0,
                                       unread_soft(mailbox_client.config_block()))}
    if mode != "messages":
        return {}
    unread = int(extra.get("remaining") or 0) + len(out.get("messages") or [])
    soft = unread_soft(mailbox_client.config_block())
    return {"history_digest": _ref(s.agent, hist, unread, soft)} \
        if unread > soft else {}
