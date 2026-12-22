"""The `to: all` hourly window as one pure function (mailbox slate M1).

The window is a *live sender* rule: `Store.send` refuses an 11th `all` from one
sender inside ALL_WINDOW_S. It does not apply to admission - `Store.admit`
carries a record the relay already holds and calls send() with courier=True,
skipping the window entirely; the sender was rate-checked where it posted.

The counting also tightens: the inline check it replaces counted any record
with `_age_s(at, stamp) < window`, and a record dated *after* `stamp` has a
negative age - every relayed `all` measured against its own old `at` counted
forever, which is how ~62 relay lines 429'd every round all day on 2026-10-10
(docs/notes/2026-10-10-mailbox-deep-dive.md, finding 4).
"""

from datetime import datetime


def _age_s(then, now) -> float:
    try:
        return (datetime.fromisoformat(str(now)) - datetime.fromisoformat(str(then))).total_seconds()
    except (TypeError, ValueError):
        return float("inf")


def all_window_hits(msgs, sender, stamp, window_s) -> list[dict]:
    """`sender`'s `to: all` records inside the window ending at `stamp`:
    `0 <= age < window_s`, so a later-dated record never counts."""
    return [m for m in msgs if m.get("to") == "all" and m.get("from") == sender
            and 0 <= _age_s(m.get("at"), stamp) < window_s]
