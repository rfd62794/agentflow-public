"""mailbox_lag.behind(): doctor's "N message(s) behind the relay" row, normalised and
in-window (Mailbox_Relay_Churn_Directive). A legacy line the hub holds under a minted
mid is not behind; a relay record older than the hub's oldest kept `at` is not behind
(the store trimmed it - it can never be held); a genuinely missing in-window record is."""

from agentflow_loop.mailbox_lag import behind
from agentflow_loop.mailbox_relay import key_of

AT_OLD = "2026-09-24T10:00:00+00:00"
AT_KEPT = "2026-10-09T10:00:00+00:00"
AT_NEW = "2026-10-10T10:00:00+00:00"


def _rec(at, mid=""):
    rec = {"at": at, "from": "x", "to": "devin", "text": f"text {at} {mid}"}
    if mid:
        rec["mid"] = mid
    return rec


def test_a_legacy_line_held_under_a_minted_mid_is_not_behind():
    relay_line = {"at": AT_KEPT, "from": "claude-cloud",
                  "to": "devin", "text": "pre-mid mail"}
    stored = {**relay_line, "mid": "01MINTED0000000000000MID-x", "id": 7}
    relay = {"keys": {key_of(relay_line)},
             "at_by_key": {key_of(relay_line): AT_KEPT}}
    assert behind(relay, [stored]) == 0


def test_a_record_older_than_the_oldest_hub_at_is_not_behind():
    old = _rec(AT_OLD, mid="01OLD0000000000000000OLD-x")
    kept = _rec(AT_KEPT, mid="01KEPT00000000000000KEPT-x")
    relay = {"keys": {key_of(old), key_of(kept)},
             "at_by_key": {key_of(old): AT_OLD, key_of(kept): AT_KEPT}}
    assert behind(relay, [kept], keep=1) == 0     # a full store: `old` predates the window


def test_a_genuinely_missing_in_window_record_is_behind():
    kept = _rec(AT_KEPT, mid="01KEPT00000000000000KEPT-x")
    missing = _rec(AT_NEW, mid="01MISSING0000000000MISS-x")
    relay = {"keys": {key_of(kept), key_of(missing)},
             "at_by_key": {key_of(kept): AT_KEPT, key_of(missing): AT_NEW}}
    assert behind(relay, [kept]) == 1


def test_a_record_with_no_at_counts_as_in_window():
    """A key without a timestamp cannot be proven out of window, so a hub that lacks
    it is behind - a missing `at` never hides real lag."""
    no_at = {"from": "x", "to": "devin", "text": "no timestamp", "mid": "01NOAT-x"}
    kept = _rec(AT_KEPT, mid="01KEPT00000000000000KEPT-x")
    relay = {"keys": {key_of(no_at)}, "at_by_key": {}}
    assert behind(relay, [kept]) == 1


def test_behind_zero_when_only_out_of_effective_window():
    """2026-10-10 on the laptop hub: resurfaced September mail pinned the hub's
    oldest `at` at 09-25, so the window_floor alone counted every trimmed relay
    record as behind (1490/1502, flat all morning). The replicator's floor bounds
    the window by count too: a full store can only hold the newest `keep` relay
    records, so the trimmed surplus between the two floors is not behind."""
    keep = 3
    stale = _rec("2026-09-20T10:00:00+00:00", mid="01STALE0000000000STALE-x")
    held = [_rec(at, mid=f"01HELD{i:019d}-x") for i, at in enumerate(
        ("2026-10-08T10:00:00+00:00", "2026-10-09T10:00:00+00:00",
         "2026-10-10T10:00:00+00:00"))]
    hub = [stale] + held                                # full store, pinned floor
    trimmed = [_rec("2026-09-25T10:00:00+00:00", mid=f"01TRIM{i:020d}-x")
               for i in range(5)]                        # between the two floors
    at_by_key = {key_of(r): r["at"] for r in hub + trimmed}
    relay = {"keys": set(at_by_key), "at_by_key": at_by_key}
    assert behind(relay, hub, keep=keep) == 0
    assert behind(relay, hub, keep=len(hub) + 5) == 5    # the old floor's answer


def test_behind_counts_in_window_missing_records():
    """Real lag still counts under the shared floor: an in-window relay record
    the hub lacks is behind (a small store's floor is empty - nothing bounds it)."""
    kept = _rec(AT_KEPT, mid="01KEPT00000000000000KEPT-x")
    missing = _rec(AT_NEW, mid="01MISSING0000000000MISS-x")
    relay = {"keys": {key_of(kept), key_of(missing)},
             "at_by_key": {key_of(kept): AT_KEPT, key_of(missing): AT_NEW}}
    assert behind(relay, [kept]) == 1
