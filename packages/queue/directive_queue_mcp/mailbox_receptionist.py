"""The triage view for a returning reader (Mailbox_Triage_Digest).

A reader who has been away meets up to MAX_KEEP messages; digest() counts them
but says nothing about what to do first. `triage` answers that over one unread
view: every actionable message (mailbox_window.ACTIONABLE) listed oldest-first
and never dropped, deduped or capped, the non-actionable mail reduced to a count
plus the newest message per (from, to, topic), and a staleness count over the
actionable set. Pure functions, no I/O - mailbox_window.selector's
mode="triage" branch calls it, and `agentflow mailbox triage` prints it.
"""

from __future__ import annotations

from datetime import timedelta

from directive_queue_mcp import mailbox_client, mailbox_window

#: needs_action text is cut here and flagged `truncated` when it is.
TEXT_MAX = 400
#: by_topic_latest shows at most this many newest-per-topic rows.
LATEST_MAX = 20
#: stale_count's default age floor, in hours.
STALE_HOURS = 72


def _reduce(m: dict) -> dict:
    """The triage row for one message: {id, mid, at, from, kind, topic, text},
    text cut at TEXT_MAX and flagged `truncated` when the cut dropped anything."""
    text = str(m.get("text") or "")
    row = {"id": m.get("id"), "mid": m.get("mid"), "at": m.get("at"),
           "from": m.get("from"), "kind": mailbox_window.kind_of(m),
           "topic": str(m.get("topic") or ""), "text": text[:TEXT_MAX]}
    if len(text) > TEXT_MAX:
        row["truncated"] = True
    return row


def _latest_per_topic(fyi: list[dict], cap: int) -> list[dict]:
    """The newest message per (from, to, topic) among the non-actionable rows,
    newest first, at most `cap` reduced rows."""
    latest: dict[tuple[str, str, str], dict] = {}
    for m in fyi:                                    # fyi arrives oldest-first
        latest[(str(m.get("from") or ""), str(m.get("to") or ""),
                str(m.get("topic") or ""))] = m      # a later copy overwrites
    rows = sorted(latest.values(), key=mailbox_client.sort_key, reverse=True)
    return [_reduce(m) for m in rows[:cap]]


def triage(messages, *, now, stale_hours: float = STALE_HOURS,
           fyi_cap: int = 0) -> dict:
    """{"needs_action", "fyi_count", "by_topic_latest", "stale_count"} over a
    view of unread messages.

    needs_action: every request/hold/handoff/verdict, oldest first, reduced by
    _reduce - NEVER dropped, deduped away or capped: a hundred waiting requests
    list a hundred rows. by_topic_latest: the newest non-actionable message per
    (from, to, topic), newest first, at most LATEST_MAX rows - a positive
    fyi_cap lowers that cap, never raises it. fyi_count: how many
    non-actionable messages were summarized away (all of them except the rows
    by_topic_latest shows). stale_count: how many of the actionable messages are
    older than stale_hours - they stay listed; it is a number for the reader to
    feel, not a filter.
    """
    ordered = sorted(messages, key=mailbox_client.sort_key)
    actionable = [m for m in ordered
                  if mailbox_window.kind_of(m) in mailbox_window.ACTIONABLE]
    fyi = [m for m in ordered
           if mailbox_window.kind_of(m) not in mailbox_window.ACTIONABLE]
    cap = min(int(fyi_cap), LATEST_MAX) if fyi_cap else LATEST_MAX
    topiced = [m for m in fyi if str(m.get("topic") or "").strip()]
    latest = _latest_per_topic(topiced, max(cap, 0))
    cutoff = None if stale_hours is None \
        else mailbox_window._as_dt(now) - timedelta(hours=float(stale_hours))
    stale = sum(1 for m in actionable
                if cutoff is not None
                and (stamp := mailbox_window._at(m)) is not None
                and stamp < cutoff)
    return {"needs_action": [_reduce(m) for m in actionable],
            "fyi_count": len(fyi) - len(latest),
            "by_topic_latest": latest,
            "stale_count": stale}
