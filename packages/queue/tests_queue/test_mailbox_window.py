"""The bounded mailbox read (Mailbox_History_And_Backlog): the pure window logic
(sort, filter, page, digest, topic collapse) and the mailbox_read contract end
to end through the fake hub - paging without gaps or repeats, the 60,000-char
cap, the non-consuming digest and first-read modes, the .bak recovery, and
`agentflow mailbox ack`."""

import json
import os
from datetime import datetime, timezone

import pytest

from directive_queue_mcp import mailbox_client as mc
from directive_queue_mcp import mailbox_window as mw
from directive_queue_mcp import server

AT = "2026-10-08T10:00:00+00:00"
NOW = datetime(2026, 10, 8, 12, tzinfo=timezone.utc)


def _msg(i, **kw):
    # "tobor" has no published signing key: its unsigned mail still delivers
    # under the default strict mode (a signing install's would drop).
    return {"id": i, "mid": f"01AAA{i:07d}-x", "at": AT,
            "from": "tobor", "to": "devin-overseer", "text": f"m{i}", **kw}


def _msgs(n, start=1, **kw):
    return [_msg(i, **kw) for i in range(start, start + n)]


# ---- the pure view ------------------------------------------------------------


def test_window_pages_oldest_first_and_says_what_is_left():
    msgs = _msgs(6)
    page, remaining, oldest = mw.window(list(reversed(msgs)), limit=4,
                                        max_age_hours=None, now=None)
    assert [m["id"] for m in page] == [1, 2, 3, 4]     # sorted before paging
    assert remaining == 2 and oldest == AT
    page, remaining, oldest = mw.window(msgs, limit=10, max_age_hours=None, now=None)
    assert len(page) == 6 and remaining == 0 and oldest is None


def test_window_filters_by_age_and_kind_and_never_hides_a_bad_at():
    recent = _msg(1, at="2026-10-08T11:00:00+00:00", kind="request")
    old = _msg(2, mid="01AAB0000002-x", at="2026-10-01T00:00:00+00:00")
    undated = _msg(3, mid="01AAC0000003-x", at="", kind="hold")
    page, remaining, _ = mw.window([old, recent, undated], limit=10,
                                   max_age_hours=24, now=NOW)
    assert [m["id"] for m in page] == [1, 3] and remaining == 0   # old fell out
    page, _, _ = mw.window([old, recent, undated], limit=10, max_age_hours=None,
                           now=NOW, kinds=["request"])
    assert [m["id"] for m in page] == [1]


def test_the_serialized_cap_drops_trailing_messages_and_counts_them():
    msgs = _msgs(39, text="x" * 3000)
    page, remaining, oldest = mw.window(msgs, limit=30, max_age_hours=None, now=None)
    assert 0 < len(page) < 30
    assert len(json.dumps(page)) <= mw.MAX_RESULT_CHARS
    assert remaining == 39 - len(page) and oldest == AT
    assert [m["id"] for m in page] == list(range(1, len(page) + 1))   # a prefix


def test_digest_counts_senders_kinds_and_actionable():
    msgs = [{"from": "a", "kind": "fyi", "text": "1"},
            {"from": "a", "kind": "request", "text": "2"},
            {"from": "b", "kind": "hold", "text": "3"},
            {"from": "b", "text": "4"}]                    # a missing kind is fyi
    d = mw.digest(msgs)
    assert d["total"] == 4 and d["actionable"] == 2
    assert d["by_sender"] == {"a": 2, "b": 2}
    assert d["by_kind"] == {"fyi": 2, "request": 1, "hold": 1}


def test_topic_collapse_keeps_the_newest_and_counts_the_hidden():
    msgs = [_msg(i, topic="conflict", text=f"conflict {i}") for i in range(1, 13)]
    untopiced = _msg(50, mid="01ZZZ0000050-x", text="solo")
    out = mw.collapse_topics(msgs + [untopiced])
    assert len(out) == 2
    assert out[0]["text"] == "conflict 12" and out[0]["collapsed"] == 11
    assert out[1]["text"] == "solo" and "collapsed" not in out[1]
    assert all("collapsed" not in m for m in msgs)          # the view, not the data
    # a topic on a single message, and different senders/topics, never collapse
    out = mw.collapse_topics([_msg(1, topic="a"), _msg(2, topic="b"),
                              {**_msg(3, topic="a"), "from": "other"}])
    assert len(out) == 3 and all("collapsed" not in m for m in out)


def test_since_accepts_an_int_a_mid_or_an_iso_timestamp():
    assert mw.since_value(5) == (5, None)
    assert mw.since_value("01MID00000000000000000MID-x") == \
        ("01MID00000000000000000MID-x", None)
    since, floor = mw.since_value("2026-10-08T12:00:00+00:00")
    assert since == 0 and floor == datetime(2026, 10, 8, 12, tzinfo=timezone.utc)


def test_bound_limit_defaults_and_clamps():
    assert mw.bound_limit(None) == mw.DEFAULT_LIMIT
    assert mw.bound_limit(999) == mw.MAX_LIMIT
    assert mw.bound_limit(0) == 0 and mw.bound_limit(-3) == 0


# ---- the tool end to end ------------------------------------------------------


def _toml(tmp_path, body):
    p = tmp_path / "agentflow.toml"
    p.write_text(body, encoding="utf-8")
    return {"AGENTFLOW_CONFIG": str(p)}


class _Hub:
    """The fake transport, pair-mode like the real hub."""

    def __init__(self, inbox=()):
        self.inbox, self.calls = list(inbox), []

    def __call__(self, hub, tok, method, path, body, timeout):
        self.calls.append((hub, method, path, body, tok))
        if method == "POST":
            return {"id": 41}
        params = dict(p.split("=", 1) for p in path.split("?", 1)[-1].split("&"))
        since = int(params.get("since") or 0)
        key = params.get("key")
        if key is None:
            return {"messages": [m for m in self.inbox if m["id"] > since]}
        return {"messages": [m for m in self.inbox
                             if (m["mid"] > key if m.get("mid") else m["id"] > since)]}


@pytest.fixture
def mcp_env(tmp_path, monkeypatch):
    tok = tmp_path / "mailbox.token"
    tok.write_text("s3cret", encoding="utf-8")
    os.chmod(tok, 0o600)
    env = _toml(tmp_path, f'[mailbox]\nhub_url = "http://b:8789"\n'
                          f'token_file = "{tok.as_posix()}"\n')
    monkeypatch.setenv("AGENTFLOW_CONFIG", env["AGENTFLOW_CONFIG"])
    monkeypatch.setenv("DQ_ACTOR", "devin-overseer")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    for var in ("AGENTFLOW_AGENT", "AGENTFLOW_MAILBOX_HUB", "AGENTFLOW_MAILBOX_TOKEN_FILE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(mc, "_request", _Hub())
    return monkeypatch


def _hub(mcp_env, inbox):
    hub = _Hub(inbox=inbox)
    mcp_env.setattr(mc, "_request", hub)
    return hub


def test_a_thousand_message_inbox_pages_without_gaps_or_repeats(mcp_env):
    _hub(mcp_env, _msgs(1000))
    mc.save_cursor("devin-overseer", (0, ""))           # past the first-read guard
    first = server.mailbox_read(limit=50)
    assert [m["id"] for m in first["messages"]] == list(range(1, 51))
    assert first["remaining"] == 950 and first["oldest_unread_at"] == AT
    seen = [m["id"] for m in first["messages"]]
    for page_no in range(2, 21):                        # pages 2..20 of 50 each
        out = server.mailbox_read(limit=50)
        assert out["remaining"] == 1000 - page_no * 50
        seen += [m["id"] for m in out["messages"]]
    assert seen == list(range(1, 1001))                 # every message, once, in order
    assert server.mailbox_read(limit=50)["messages"] == []


def test_the_result_never_exceeds_the_character_cap(mcp_env):
    _hub(mcp_env, _msgs(29, text="x" * 4000))
    mc.save_cursor("devin-overseer", (0, ""))
    out = server.mailbox_read(limit=200)
    assert 0 < len(out["messages"]) < 29
    assert len(json.dumps(out["messages"])) <= mw.MAX_RESULT_CHARS
    assert out["remaining"] == 29 - len(out["messages"])
    nxt = server.mailbox_read(limit=200)
    assert nxt["messages"][0]["id"] == len(out["messages"]) + 1   # resumed, no gap


def test_digest_mode_summarizes_and_never_moves_the_cursor(mcp_env):
    inbox = _msgs(80) + [_msg(500, mid="01ZZZ0000500-x", kind="request", text="act")]
    _hub(mcp_env, inbox)
    mc.save_cursor("devin-overseer", (0, ""))
    out = server.mailbox_read(mode="digest")
    assert out["mode"] == "digest" and out["digest"]["total"] == 81
    assert out["digest"]["actionable"] == 1
    assert [m["id"] for m in out["messages"]] == [500]            # actionable only
    again = server.mailbox_read()                                # cursor unmoved
    assert [m["id"] for m in again["messages"]] == list(range(1, 51))
    assert again["remaining"] == 31


def test_the_first_read_is_a_digest_plus_the_last_day_not_a_flood(mcp_env):
    now = datetime.now(timezone.utc)
    old = _msgs(300, at="2026-09-01T00:00:00+00:00")              # weeks old
    recent = _msgs(3, start=900, at=now.isoformat(timespec="seconds"))
    _hub(mcp_env, old + recent)
    out = server.mailbox_read()
    assert out["first_read"] is True and out["mode"] == "digest"
    assert out["digest"]["total"] == 303 and out["digest"]["actionable"] == 0
    assert [m["id"] for m in out["messages"]] == [900, 901, 902]  # the 24h page
    # the guard marked the name seen: the next read pages the backlog normally
    second = server.mailbox_read()
    assert "first_read" not in second
    assert [m["id"] for m in second["messages"]] == list(range(1, 51))
    assert second["remaining"] == 253


def test_a_corrupt_cursor_recovers_through_bak_instead_of_replaying(mcp_env,
                                                                  tmp_path):
    cursor = mc.cursor_path("devin-overseer")
    cursor.parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / ".agentflow" / (cursor.name + ".bak")).write_text(
        json.dumps({"seq": 0, "key": "01AAA0000050-x"}), encoding="utf-8")
    cursor.write_text('{"seq": 0, "key": "01AAA0000050', encoding="utf-8")
    _hub(mcp_env, _msgs(100))
    out = server.mailbox_read()
    assert out["recovered_from"] == "bak"
    assert [m["id"] for m in out["messages"]] == list(range(51, 101))


def test_a_corrupt_cursor_with_no_backup_is_not_a_first_read(mcp_env, tmp_path):
    cursor = mc.cursor_path("devin-overseer")
    cursor.parent.mkdir(parents=True, exist_ok=True)
    cursor.write_text("garbage", encoding="utf-8")
    _hub(mcp_env, _msgs(80))
    out = server.mailbox_read()
    assert out["cursor_state"] == "corrupt" and "first_read" not in out
    assert len(out["messages"]) == 50 and out["remaining"] == 30   # bounded anyway


def test_topiced_mail_collapses_to_the_newest_on_read(mcp_env):
    inbox = [_msg(i, mid=f"01TOP{i:07d}-x", topic="conflict", text=f"again {i}")
             for i in range(1, 13)]
    inbox.append(_msg(50, mid="01ZZZ0000050-x", text="solo"))
    _hub(mcp_env, inbox)
    mc.save_cursor("devin-overseer", (0, ""))
    out = server.mailbox_read()
    assert [m["text"] for m in out["messages"]] == ["again 12", "solo"]
    assert out["messages"][0]["collapsed"] == 11
    assert "+11 collapsed" in mc.render(out["messages"][0])


def test_since_accepts_a_mid_or_an_iso_timestamp_without_moving_the_cursor(mcp_env):
    _hub(mcp_env, _msgs(10))
    mc.save_cursor("devin-overseer", (0, ""))
    out = server.mailbox_read(since="01AAA0000004-x")
    assert [m["id"] for m in out["messages"]] == list(range(5, 11))
    out = server.mailbox_read(since="2026-10-08T09:59:00+00:00")   # _msgs are 10:00
    assert len(out["messages"]) == 10
    assert [m["id"] for m in server.mailbox_read()["messages"]] == list(range(1, 11))


def test_kinds_and_max_age_hours_filter_the_read(mcp_env):
    now = datetime.now(timezone.utc)
    inbox = _msgs(3, at="2026-09-01T00:00:00+00:00")          # old
    inbox += [_msg(10, kind="request", at=now.isoformat(timespec="seconds")),
              _msg(11, kind="fyi", at=now.isoformat(timespec="seconds"))]
    _hub(mcp_env, inbox)
    mc.save_cursor("devin-overseer", (0, ""))
    out = server.mailbox_read(kinds=["request"])
    assert [m["id"] for m in out["messages"]] == [10]
    out = server.mailbox_read(max_age_hours=24, since=0)
    assert sorted(m["id"] for m in out["messages"]) == [10, 11]
    # a filtered read is a view: the cursor never passed the filtered-out mail
    assert mc.load_cursor("devin-overseer") == (0, "")


def test_mailbox_send_carries_the_topic(mcp_env):
    hub = _hub(mcp_env, [])
    out = server.mailbox_send("claude-cloud", "conflict", kind="fyi", topic="c-1")
    assert out["sent"]
    assert hub.calls[-1][3]["topic"] == "c-1"


# ---- the history digest ref (Mailbox_History_Digest) ----------------------------


class _HistHub(_Hub):
    """_Hub plus the real hub's GET /history/<name> route."""

    def __init__(self, inbox=(), history=None):
        super().__init__(inbox)
        self.history = history

    def __call__(self, hub, tok, method, path, body, timeout):
        if path.startswith("/history/"):
            if self.history is None:
                raise mc.MailboxError("hub refused (404): no history")
            return {"history": self.history}
        return super().__call__(hub, tok, method, path, body, timeout)


def _history_file(actions=2):
    return {"recipient": "devin-overseer",
            "updated_at": "2026-10-14T11:00:00+00:00",
            "through_seq": 40, "through_mid": "01AAA0000040-x",
            "needs_action": [{"id": i, "kind": "request", "text": f"act {i}"}
                             for i in range(1, actions + 1)],
            "by_topic_latest": [], "counts": {"total": 40, "stale": 0}, "days": []}


def test_read_below_soft_limit_is_byte_identical_to_today(mcp_env):
    """Under the soft limit the reply keeps exactly today's shape - no history
    key and no history_digest ref, even when the hub has a digest file."""
    mcp_env.setattr(mc, "_request", _HistHub(inbox=_msgs(5), history=_history_file()))
    mc.save_cursor("devin-overseer", (0, ""))
    out = server.mailbox_read(limit=50)
    assert set(out) == {"as", "messages", "via", "remaining", "oldest_unread_at"}
    assert "history" not in out and "history_digest" not in out
    assert [m["id"] for m in out["messages"]] == [1, 2, 3, 4, 5]
    assert out["remaining"] == 0 and out["oldest_unread_at"] is None


# ---- agentflow mailbox ack -----------------------------------------------------


def test_mailbox_ack_upto_marks_a_point_read_and_never_goes_back(mcp_env):
    _hub(mcp_env, _msgs(10))
    from agentflow_loop import cli
    assert cli.main(["mailbox", "ack", "--upto", "01AAA0000004-x"]) == 0
    assert mc.load_cursor("devin-overseer") == (0, "01AAA0000004-x")
    assert [m["id"] for m in server.mailbox_read()["messages"]] == list(range(5, 11))
    # a lower point never moves the cursor back (the read above already took it to 10)
    assert cli.main(["mailbox", "ack", "--upto", "01AAA0000002-x"]) == 0
    assert mc.load_cursor("devin-overseer") == (0, "01AAA0000010-x")


def test_mailbox_ack_all_marks_everything_read(mcp_env):
    _hub(mcp_env, _msgs(10))
    from agentflow_loop import cli
    assert cli.main(["mailbox", "ack", "--all"]) == 0
    assert server.mailbox_read()["messages"] == []
