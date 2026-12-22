"""Read-time views over mailbox messages (Mailbox_History_And_Backlog_Directive).

An inbox can be thousands of messages deep (1,066 / 1.25M characters in one
2026-10-08 read). This module is the pure logic turning "everything new" into a
bounded page a reader can work through: sorted oldest-first, filtered by kind
and age, capped by count and by serialized size, summarized as a digest, and
with repeat mail on one `topic` collapsed to its newest copy. No I/O, no
signing, no cursor files - the `select` seam on mailbox_client.read_new /
mailbox_relay.read_any calls it through `selector`, so the saved cursor can
move only past what a page actually showed.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from directive_queue_mcp import mailbox_client                  # sort_key

#: the kinds a person or model has to answer - the digest counts them apart,
#: and mode="digest" returns only them.
ACTIONABLE = frozenset({"request", "hold", "handoff", "verdict"})

DEFAULT_LIMIT = 50
MAX_LIMIT = 200
MAX_RESULT_CHARS = 60_000
FIRST_READ_HOURS = 24
TOPIC_MAX = 80

#: mark() adds verified/verify_reason/signer to every returned message; the page
#: is sized before those fields exist, so each message budgets them in advance.
_MARK_RESERVE = 240


def bound_limit(limit) -> int:
    """The `limit` a read may use: DEFAULT_LIMIT when absent or unreadable,
    clamped to 0..MAX_LIMIT."""
    try:
        value = int(limit)
    except (TypeError, ValueError):
        value = DEFAULT_LIMIT
    return min(max(value, 0), MAX_LIMIT)


def _at(m: dict) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(str(m.get("at") or ""))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def kind_of(m: dict) -> str:
    """The message's kind; untyped mail (pre-KINDS lines, a missing field) is fyi."""
    return str(m.get("kind") or "").strip().lower() or "fyi"


def _as_dt(now) -> datetime:
    if isinstance(now, datetime):
        return now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc)


def eligible(messages, *, max_age_hours=None, now=None, kinds=None) -> list[dict]:
    """The read's candidate set, oldest first: sorted by sort_key, filtered to
    `kinds` (a list of kind names) and to mail younger than `max_age_hours` -
    a missing or unparseable `at` never hides a message."""
    kind_set = {str(k).strip().lower() for k in kinds} if kinds else None
    cutoff = _as_dt(now) - timedelta(hours=float(max_age_hours)) \
        if max_age_hours is not None else None
    out = []
    for m in sorted(messages, key=mailbox_client.sort_key):
        if kind_set is not None and kind_of(m) not in kind_set:
            continue
        stamp = _at(m)
        if cutoff is not None and stamp is not None and stamp < cutoff:
            continue
        out.append(m)
    return out


def fit_chars(page, rest, max_chars: int = MAX_RESULT_CHARS) -> tuple[list, list]:
    """(kept, rest): move trailing page messages into `rest` until the kept page
    serializes under `max_chars` - a message is never cut mid-text, and mark()'s
    not-yet-added fields are pre-reserved per message."""
    if max_chars is None:
        return list(page), list(rest)
    budget = int(max_chars) - 2                                # the [ ] brackets
    kept, used = [], 0
    for i, m in enumerate(page):
        size = len(json.dumps(m, default=str)) + _MARK_RESERVE + 1   # + the comma
        if i and used + size > budget:
            return kept, list(page[i:]) + list(rest)
        kept.append(m)
        used += size
    return kept, list(rest)


def page(eligible_msgs, *, limit, max_chars: int = MAX_RESULT_CHARS):
    """(page, remaining, oldest_unread_at): the first `limit` eligible messages,
    trimmed to `max_chars` serialized characters. `remaining` counts every
    eligible message left out; `oldest_unread_at` is the `at` of the first one,
    or None when the page covered them all."""
    take = max(int(limit), 0)
    shown, rest = fit_chars(list(eligible_msgs)[:take],
                            list(eligible_msgs)[take:], max_chars)
    oldest = str(rest[0].get("at") or "") or None if rest else None
    return shown, len(rest), oldest


def window(messages, *, limit, max_age_hours, now, kinds=None):
    """The whole read view in one call: (page, remaining, oldest_unread_at) -
    sorted by sort_key, oldest first, filtered, capped at `limit` messages and
    MAX_RESULT_CHARS serialized characters."""
    return page(eligible(messages, max_age_hours=max_age_hours, now=now,
                         kinds=kinds),
                limit=limit)


def digest(messages) -> dict:
    """{"total", "by_sender", "by_kind", "actionable"} over the given view;
    `actionable` counts request/hold/handoff/verdict - the mail someone has to
    answer, the way mail_fold's allow-list already treats it."""
    by_sender: dict[str, int] = {}
    by_kind: dict[str, int] = {}
    actionable = 0
    for m in messages:
        sender = str(m.get("from") or "?")
        by_sender[sender] = by_sender.get(sender, 0) + 1
        kind = kind_of(m)
        by_kind[kind] = by_kind.get(kind, 0) + 1
        if kind in ACTIONABLE:
            actionable += 1
    return {"total": len(messages), "by_sender": by_sender,
            "by_kind": by_kind, "actionable": actionable}


def collapse_topics(messages) -> list[dict]:
    """Read-time repeat collapse: among messages carrying `topic`, each
    (from, to, topic) group shows only its newest message, which gains
    "collapsed": <how many older copies it stands for>. Mail without a topic is
    untouched, and nothing is deleted anywhere - this is a view, not the store."""
    ordered = sorted(messages, key=mailbox_client.sort_key)
    groups: dict[tuple[str, str, str], list[int]] = {}
    for i, m in enumerate(ordered):
        topic = str(m.get("topic") or "").strip()
        if topic:
            groups.setdefault((str(m.get("from") or ""), str(m.get("to") or ""),
                               topic), []).append(i)
    newest = {idxs[-1]: len(idxs) for idxs in groups.values() if len(idxs) > 1}
    keep = {idxs[-1] for idxs in groups.values()}
    out = []
    for i, m in enumerate(ordered):
        topic = str(m.get("topic") or "").strip()
        if topic and i not in keep:
            continue                                # an older copy of the same topic
        if i in newest:
            m = dict(m)
            m["collapsed"] = newest[i] - 1
        out.append(m)
    return out


def since_value(since):
    """(cursor-like, at_floor) for a `since` argument: None/int/digit/dict/tuple
    passes through as the cursor it already is; an ISO timestamp becomes an `at`
    floor over the full view; anything else (a mid, for instance) is a key floor."""
    if since is None or isinstance(since, (int, float, list, tuple, dict)):
        return since, None
    text = str(since).strip()
    if not text:
        return None, None
    if text.lstrip("-").isdigit() or text.startswith("{"):
        return since, None
    try:
        stamp = datetime.fromisoformat(text)
    except ValueError:
        return since, None                 # a mid - or anything cursor_pair reads
    return 0, stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def _at_floor_filter(messages, floor: datetime) -> list[dict]:
    """Messages strictly after the `at` floor; an unparseable `at` never hides."""
    return [m for m in messages if _at(m) is None or _at(m) > floor]


def selector(*, first: bool = False, mode: str = "messages", limit=DEFAULT_LIMIT,
             max_age_hours=None, now=None, kinds=None, at_floor=None,
             extra=None):
    """The `select` seam read_new / read_any take. Given the merged new-message
    list it returns the page this read shows - the cursor may move only across
    that - and records into `extra` (a dict the caller keeps): "remaining" and
    "oldest_unread_at" always, plus "digest"/"mode"/"first_read" for the digest
    views. `first` is the first-read guard: a digest of everything new plus the
    last FIRST_READ_HOURS of messages. mode="digest" keeps the actionable mail;
    mode="triage" returns no page at all - it records mailbox_receptionist's
    triage dict ("triage") and, being a view like digest, consumes nothing."""
    sink = extra if extra is not None else {}

    def select(new_msgs):
        view = collapse_topics(new_msgs)
        if at_floor is not None:
            view = _at_floor_filter(view, at_floor)
        if first:
            fresh = eligible(view, max_age_hours=FIRST_READ_HOURS, now=now,
                             kinds=kinds)
            shown, remaining, oldest = page(fresh, limit=limit)
            sink.update(mode="digest", first_read=True, digest=digest(view),
                        remaining=remaining, oldest_unread_at=oldest)
            return shown
        keep = eligible(view, max_age_hours=max_age_hours, now=now, kinds=kinds)
        if mode == "digest":
            shown, remaining, oldest = page(
                [m for m in keep if kind_of(m) in ACTIONABLE], limit=limit)
            sink.update(mode="digest", digest=digest(keep),
                        remaining=remaining, oldest_unread_at=oldest)
            return shown
        if mode == "triage":
            from directive_queue_mcp import mailbox_receptionist
            # the receptionist works on the uncollapsed view: needs_action is
            # never deduped away, and the per-topic collapse is its own job.
            unread = eligible(new_msgs if at_floor is None
                              else _at_floor_filter(new_msgs, at_floor),
                              max_age_hours=max_age_hours, now=now, kinds=kinds)
            out = mailbox_receptionist.triage(unread, now=now)
            sink.update(mode="triage", triage=out, remaining=len(unread),
                        oldest_unread_at=(str(unread[0].get("at") or "") or None)
                        if unread else None)
            return []                                # the triage dict is the answer
        shown, remaining, oldest = page(keep, limit=limit)
        sink.update(remaining=remaining, oldest_unread_at=oldest)
        return shown

    return select
