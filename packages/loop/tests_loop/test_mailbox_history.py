"""mailbox_history: the rolling per-recipient digest file the Manager keeps
fresh (Mailbox_History_Digest).

update() maintains <state dir>/mailbox-history/<recipient>.json - needs_action
and by_topic_latest built with mailbox_receptionist.triage so the file and
mode="triage" never disagree, a rolling `days` window, and a cursor
(through_seq/through_mid) that makes every later pass fold only newer mail.
All hermetic: tmp_path state dirs, injected `now`, no hub, no relay.
"""

import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from agentflow_loop import mailbox_history

NOW = datetime(2026, 10, 14, 12, 0, tzinfo=timezone.utc)


def _at(days_ago=0, hours=0):
    return (NOW - timedelta(days=days_ago, hours=hours)).isoformat(timespec="seconds")


def _msg(i, kind="fyi", sender="alice", to="devin", days_ago=0, topic="", text=""):
    m = {"id": i, "mid": f"01HST{i:07d}-x", "at": _at(days_ago), "from": sender,
         "to": to, "kind": kind, "text": text or f"m{i}"}
    if topic:
        m["topic"] = topic
    return m


def _read(path, name):
    return json.loads(
        (path / "mailbox-history" / f"{name}.json").read_text(encoding="utf-8"))


def test_update_builds_file_with_needs_action_and_topics(tmp_path):
    """One pass over a mixed backlog writes the whole shape: every actionable
    message reduced in needs_action, the newest per topic in by_topic_latest,
    per-day counts, by_kind/by_sender totals and the fold cursor."""
    msgs = [_msg(1, kind="request", text="approve me"),
            _msg(2, kind="hold", text="hold this"),
            _msg(3, topic="beat", text="beat v1"),
            _msg(4, topic="beat", text="beat v2"),
            _msg(5, sender="carol")]
    out = mailbox_history.update(tmp_path, "devin", msgs, NOW)
    assert out["recipient"] == "devin" and out["updated_at"] == NOW.isoformat(timespec="seconds")
    assert out["through_seq"] == 5 and out["through_mid"] == "01HST0000005-x"
    assert [r["id"] for r in out["needs_action"]] == [1, 2]          # oldest first
    assert out["needs_action"][0]["text"] == "approve me"
    assert [r["id"] for r in out["by_topic_latest"]] == [4]          # newest of the topic
    assert out["counts"]["total"] == 5
    assert out["counts"]["by_kind"] == {"request": 1, "hold": 1, "fyi": 3}
    assert out["counts"]["by_sender"] == {"alice": 4, "carol": 1}
    assert out["days"] == [{"date": _at()[:10], "count": 5,
                            "kinds": {"request": 1, "hold": 1, "fyi": 3},
                            "senders": {"alice": 4, "carol": 1}}]
    on_disk = _read(tmp_path, "devin")
    assert on_disk["needs_action"] == out["needs_action"]            # the write landed
    raw = (tmp_path / "mailbox-history" / "devin.json").read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")                        # UTF-8, no BOM


def test_update_is_incremental_and_idempotent(tmp_path):
    """The through-cursor folds only newer mail; a second pass over the same
    input rewrites nothing (the file is byte-identical, updated_at included)."""
    msgs = [_msg(1), _msg(2, kind="request")]
    first = mailbox_history.update(tmp_path, "devin", msgs, NOW)
    path = tmp_path / "mailbox-history" / "devin.json"
    before = path.read_bytes()
    again = mailbox_history.update(tmp_path, "devin", msgs, NOW + timedelta(hours=1))
    assert path.read_bytes() == before                                # a true no-op
    assert again["updated_at"] == first["updated_at"]
    more = msgs + [_msg(3, kind="verdict"), _msg(4)]
    out = mailbox_history.update(tmp_path, "devin", more,
                                 NOW + timedelta(hours=2))
    assert out["through_seq"] == 4 and out["through_mid"] == "01HST0000004-x"
    assert out["counts"]["total"] == 4
    assert [r["id"] for r in out["needs_action"]] == [2, 3]            # no re-fold
    assert len(out["days"]) == 1 and out["days"][0]["count"] == 4


def test_rolling_window_drops_old_days_but_keeps_unanswered_actionable(tmp_path):
    """A message older than the 30-day window falls out of `days`, but an
    actionable entry stays listed until it is answered (a reply from the
    recipient to the sender, sorting after it) or 90 days old."""
    old_fyi = _msg(1, days_ago=45)
    old_req = _msg(2, kind="request", days_ago=45)
    newer = _msg(3, kind="request", sender="bob", days_ago=2)
    out = mailbox_history.update(tmp_path, "devin", [old_fyi, old_req, newer], NOW)
    assert [d["date"] for d in out["days"]] == [_at(2)[:10]]           # 45d bucket gone
    assert [r["id"] for r in out["needs_action"]] == [2, 3]            # both requests stay
    # a reply from the recipient to the request's sender answers it
    reply = {"id": 4, "mid": "01HST0000004-x", "at": _at(1),
             "from": "devin", "to": "alice", "kind": "fyi", "text": "done"}
    out = mailbox_history.update(tmp_path, "devin", [old_fyi, old_req, newer, reply],
                                 NOW + timedelta(hours=1))
    assert [r["id"] for r in out["needs_action"]] == [3]
    # and a request older than actionable_keep_days (90) ages out on its own
    ancient = _msg(5, kind="request", days_ago=91)
    out = mailbox_history.update(tmp_path, "devin",
                                 [old_fyi, old_req, newer, reply, ancient],
                                 NOW + timedelta(hours=2))
    assert [r["id"] for r in out["needs_action"]] == [3]


def test_bad_recipient_name_refused(tmp_path):
    """The file name is a path component: anything outside the hub's _NAME_RE
    (traversal, slashes, dots, routed kinds) is refused before any write."""
    for bad in ("../x", "a/b", "A Name", "agent:01X", "all", "", "x" * 41):
        with pytest.raises(ValueError):
            mailbox_history.update(tmp_path, bad, [_msg(1)], NOW)
    assert not (tmp_path / "mailbox-history").exists()                 # nothing written


def test_atomic_write_survives_interrupted_replace(tmp_path, monkeypatch):
    """The write is temp-file-then-os.replace: a replace that fails mid-write
    leaves the previously stored file byte-intact, and the next pass recovers."""
    mailbox_history.update(tmp_path, "devin", [_msg(1)], NOW)
    original = (tmp_path / "mailbox-history" / "devin.json").read_bytes()
    calls = {"n": 0}
    real_replace = os.replace

    def once(src, dst):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("simulated interrupted replace")
        return real_replace(src, dst)

    monkeypatch.setattr(mailbox_history.os, "replace", once)
    with pytest.raises(OSError):
        mailbox_history.update(tmp_path, "devin", [_msg(1), _msg(2)], NOW)
    assert (tmp_path / "mailbox-history" / "devin.json").read_bytes() == original
    out = mailbox_history.update(tmp_path, "devin", [_msg(1), _msg(2)], NOW)
    assert out["through_seq"] == 2 and out["counts"]["total"] == 2
