"""The rolling per-recipient history digest (Mailbox_History_Digest).

A reader gone for days cannot be answered by the first-read guard (the last 24
hours) or by the newest page of raw mail. This module maintains one JSON file
per recipient at <state dir>/mailbox-history/<recipient>.json and serves it
back: needs_action and by_topic_latest are mailbox_receptionist.triage() rows,
so the file and mode="triage" can never disagree; days keeps per-date counts
for the last DAYS_WINDOW days; counts totals the window plus any actionable
rows still kept past it. update() is incremental - through_seq/through_mid is
the same cursor pair a read uses, so a later pass folds only newer mail - and
idempotent: when nothing moved the file is not rewritten at all.

The file's only writer is the Manager's loop slot (mailbox_manager.history_digests,
run from the observer tick on the install that hosts the hub); the hub serves
it read-only at GET /history/<name> through reply(). An actionable row stays
until it is answered (a stored message from the recipient to the row's sender,
sorting after the row) or older than the Janitor's actionable_keep_days.
"""

from __future__ import annotations

import json
import os
from datetime import timedelta
from pathlib import Path

from directive_queue_mcp import mailbox_client, mailbox_receptionist, mailbox_window

from agentflow_loop.mailbox import _NAME_RE
from agentflow_loop.mailbox_lock import unique_tmp

DIRNAME = "mailbox-history"
DAYS_WINDOW = 30                         # a `days` row rolls off past this age
ACTIONABLE_KEEP_DAYS = 90                # the Janitor's actionable_keep_days
STALE_HOURS = mailbox_receptionist.STALE_HOURS
MAX_ENTRIES = 200


def _path(state_dir, recipient: str) -> Path:
    return Path(state_dir) / DIRNAME / f"{recipient}.json"


def load(state_dir, recipient: str) -> dict | None:
    """The stored digest file, or None when absent, unreadable or not a dict."""
    try:
        data = json.loads(_path(state_dir, recipient).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _seq(m: dict) -> int:
    try:
        return int(m.get("id") or m.get("seq") or 0)
    except (TypeError, ValueError):
        return 0


def _is_new(m: dict, seq: int, mid: str) -> bool:
    """The cursor-pair rule: mid mail folds on mid > through_mid, legacy on seq."""
    key = mailbox_client.msg_key(m)
    return key > mid if key else _seq(m) > seq


def _answered(row: dict, replies: list[dict]) -> bool:
    """An actionable row is answered once the recipient has replied to its
    sender: a stored `from: <recipient> to: row.from` message sorting after the
    row (sort_key - the same order a read pages by)."""
    key, who = mailbox_client.sort_key(row), str(row.get("from") or "")
    return any(str(r.get("to") or "") == who and mailbox_client.sort_key(r) > key
               for r in replies)


def _bump_day(days: dict, m: dict) -> None:
    """Fold one dated inbound message into its per-date bucket."""
    stamp = mailbox_window._at(m)
    if stamp is None:
        return                                          # undated folds nowhere
    date = stamp.date().isoformat()
    day = days.setdefault(date, {"date": date, "count": 0,
                                 "kinds": {}, "senders": {}})
    day["count"] = int(day.get("count") or 0) + 1
    kind, sender = mailbox_window.kind_of(m), str(m.get("from") or "?")
    day["kinds"][kind] = int(day["kinds"].get(kind) or 0) + 1
    day["senders"][sender] = int(day["senders"].get(sender) or 0) + 1


def update(path, recipient, messages, now, *, max_entries=MAX_ENTRIES) -> dict:
    """Fold the store view into <path>/mailbox-history/<recipient>.json; return
    the file dict. `messages` is unfiltered: mail TO the recipient feeds the
    digest, mail FROM it marks actionable rows answered. The write is a temp
    file then os.replace - a failed replace leaves the old file intact - and a
    pass that moved nothing writes nothing (same input twice is a no-op)."""
    name = str(recipient or "")
    if not _NAME_RE.match(name) or name == "all":
        raise ValueError(f"history recipient must be an agent name, got {recipient!r}")
    now = mailbox_window._as_dt(now)
    old = load(path, name) or {}
    seq, mid = int(old.get("through_seq") or 0), str(old.get("through_mid") or "")
    inbound = [m for m in messages if str(m.get("to") or "") == name]
    replies = [m for m in messages if str(m.get("from") or "") == name]
    fresh = [m for m in sorted(inbound, key=mailbox_client.sort_key)
             if _is_new(m, seq, mid)]
    triaged = mailbox_receptionist.triage(fresh, now=now) \
        if fresh else {"needs_action": [], "by_topic_latest": []}

    cutoff = (now - timedelta(days=DAYS_WINDOW)).date().isoformat()
    days = {str(d.get("date")): d for d in (old.get("days") or [])
            if isinstance(d, dict) and str(d.get("date") or "") >= cutoff}
    for m in fresh:
        _bump_day(days, m)
    day_list = [d for d in sorted(days.values(), key=lambda d: str(d.get("date")))
                if str(d.get("date") or "") >= cutoff][-max_entries:]

    keep_floor = now - timedelta(days=ACTIONABLE_KEEP_DAYS)
    needs, seen = [], set()
    for row in list(old.get("needs_action") or []) + triaged["needs_action"]:
        stamp = mailbox_window._at(row)
        if (stamp is not None and stamp < keep_floor) or _answered(row, replies):
            continue
        key = mailbox_client.dedup_key(row)
        if key not in seen:
            seen.add(key)
            needs.append(row)
    needs.sort(key=mailbox_client.sort_key)

    topics = {}
    for row in list(old.get("by_topic_latest") or []) + triaged["by_topic_latest"]:
        tkey = (str(row.get("from") or ""), str(row.get("topic") or ""))
        cur = topics.get(tkey)
        if cur is None or mailbox_client.sort_key(row) > mailbox_client.sort_key(cur):
            topics[tkey] = row
    topic_list = sorted(topics.values(), key=mailbox_client.sort_key,
                        reverse=True)[:max_entries]

    stale = sum(1 for r in needs
                if (stamp := mailbox_window._at(r)) is not None
                and stamp < now - timedelta(hours=STALE_HOURS))
    counts = {"total": 0, "by_kind": {}, "by_sender": {}, "stale": stale}
    for row in day_list + [r for r in needs
                           if (s := mailbox_window._at(r)) is not None
                           and s.date().isoformat() < cutoff]:
        counts["total"] += 1 if "count" not in row else int(row.get("count") or 0)
        kinds = row.get("kinds") or {mailbox_window.kind_of(row): 1}
        senders = row.get("senders") or {str(row.get("from") or "?"): 1}
        for k, n in kinds.items():
            counts["by_kind"][k] = counts["by_kind"].get(k, 0) + int(n or 0)
        for s, n in senders.items():
            counts["by_sender"][s] = counts["by_sender"].get(s, 0) + int(n or 0)

    seq = max([seq] + [_seq(m) for m in inbound])
    mid = max([mid] + [mailbox_client.msg_key(m) for m in inbound
                       if mailbox_client.msg_key(m)])
    out = {"recipient": name, "updated_at": now.isoformat(timespec="seconds"),
           "through_seq": seq, "through_mid": mid,
           "needs_action": needs, "by_topic_latest": topic_list,
           "counts": counts, "days": day_list}
    if old and {k: v for k, v in old.items() if k != "updated_at"} == \
            {k: v for k, v in out.items() if k != "updated_at"}:
        return old                                   # nothing moved: a no-op
    target = _path(path, name)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = unique_tmp(target)
    try:
        tmp.write_text(json.dumps(out, ensure_ascii=False, sort_keys=True),
                       encoding="utf-8")
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    return out


def reply(reply_fn, store, name: str):
    """The hub's GET /history/<name> half: {"history": <file>} on 200, a 400 on
    a name outside the hub's _NAME_RE (it is a path component), a 404 when no
    digest was ever written for it. Token-checked by the handler, like /inbox."""
    name = str(name or "")
    if not _NAME_RE.match(name):
        return reply_fn(400, {"error": "history takes an agent name"})
    data = load(Path(store.path).parent, name)
    if data is None:
        return reply_fn(404, {"error": f"no history for {name}"})
    return reply_fn(200, {"history": data})
