"""Cross-install power requests over the signed mailbox (Power_On_Command_Directive):
a peer's request applies only when it verifies, its signer install is in this install's
[power] remote_from, the acting actor passes this install's own may_set_power rules, and
it is fresh and not a replay. tmp state dirs and canned mail records - never a real
mailbox or network call."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from agentflow_loop import power as pw
from agentflow_loop import power_remote
from tests_loop.test_tick import settings


def mc_pair(value):
    from directive_queue_mcp import mailbox_client
    return mailbox_client.cursor_pair(value)

NOW = datetime(2026, 9, 27, 15, 0, tzinfo=timezone.utc)
SIGNER = "personal-laptop"
WATCH = "devin-overseer"


def st(tmp_path, **power_keys):
    s = settings(tmp_path)
    s.state_dir.mkdir(parents=True, exist_ok=True)
    s.approvers = ("robert",)
    s.power = power_keys
    return s


def msg(payload=None, *, id=1, at=None, verified=True, signer=SIGNER, from_="robert",
        text=None):
    return {"id": id, "from": from_, "to": WATCH,
            "at": at if at is not None else NOW.isoformat(),
            "verified": verified, "signer": signer if verified is True else "",
            "sigkey": signer, "verify_reason": "ok" if verified is True else "bad sig",
            "text": text if text is not None else json.dumps(payload or {})}


def request(**kw):
    return {"kind": "power_request", "mode": "low", "reason": "Robert 15:02: low", **kw}


def _inbox(tmp_path, monkeypatch, msgs, **power_keys):
    """Settings whose check_inbox reads `msgs` for the watched name, with the ack reply
    stubbed to a recorder - no mailbox client call happens anywhere."""
    from agentflow_loop import mail_beat
    s = st(tmp_path, **power_keys)
    monkeypatch.setattr(mail_beat, "_block", lambda settings: {"watch": [WATCH]})
    replies = []
    monkeypatch.setattr(power_remote, "_reply",
                        lambda settings, m, decision: replies.append((m["id"], decision)))
    read = lambda ms, block, since: ("hub", list(msgs), "")
    return s, read, replies


# ---- sending ----------------------------------------------------------------------------

def test_send_request_refuses_a_bad_request_before_touching_the_mailbox(tmp_path, monkeypatch):
    s = st(tmp_path)
    calls = []
    monkeypatch.setattr("directive_queue_mcp.mailbox_client.settings",
                        lambda *a, **k: calls.append("settings"))
    monkeypatch.setattr("directive_queue_mcp.mailbox_client.send",
                        lambda *a, **k: calls.append("send"))
    monkeypatch.setattr("agentflow_loop.mailbox_relay.send_any",
                        lambda *a, **k: calls.append("send_any"))
    for mode, for_, reason in (("turbo", None, "r"), ("max", None, "r"),
                               ("low", "soon", "r"), ("low", None, "  ")):
        with pytest.raises(power_remote.PowerRemoteError):
            power_remote.send_request(s, "devin-overseer", mode, for_, reason, actor="cli")
    assert calls == []                              # validation refused before the mailbox


def test_send_request_builds_a_json_payload_that_rides_inside_text(tmp_path, monkeypatch):
    s = st(tmp_path)
    from directive_queue_mcp import mailbox_client
    from agentflow_loop import mailbox_relay
    seen = {}
    monkeypatch.setattr(mailbox_client, "settings",
                        lambda *a, **k: mailbox_client.Settings(
                            hubs=("http://hub",), token_file="t", agent="devin-overseer"))
    monkeypatch.setattr(mailbox_client, "config_block", lambda *a, **k: {})

    def fake_send(ms, block, to, text):
        seen.update(to=to, text=text)
        return "hub", 42, ""

    monkeypatch.setattr(mailbox_relay, "send_any", fake_send)
    out = power_remote.send_request(s, "devin-overseer", "low", "2h",
                                    "Robert 15:02: low for 2h", actor="robert-claude-laptop")
    assert out == {"sent": 42, "via": "hub", "to": "devin-overseer"}
    assert json.loads(seen["text"]) == {"kind": "power_request", "mode": "low", "for": "2h",
                                        "reason": "Robert 15:02: low for 2h",
                                        "requested_by": "robert-claude-laptop"}


# ---- the apply gate ----------------------------------------------------------------------

def test_a_verified_listed_approver_request_is_applied(tmp_path):
    s = st(tmp_path, remote_from=[SIGNER])
    payload = request(for_="2h", requested_by="robert")
    d = power_remote._decide(s, msg(payload), payload, NOW)
    assert d["applied"] is True and d["mode"] == "low"
    rec = pw.read(s, NOW.astimezone())
    assert rec["set_by"] == f"remote:{SIGNER}:robert"
    assert rec["reason"] == "Robert 15:02: low"


def test_unverified_and_unsigned_requests_are_refused(tmp_path):
    s = st(tmp_path, remote_from=[SIGNER])
    for verified in (False, "unsigned"):
        payload = request()
        d = power_remote._decide(s, msg(payload, verified=verified), payload, NOW)
        assert d["applied"] is False and "not verified" in d["why"]
    assert not (s.state_dir / "power.json").exists()


def test_a_signer_not_in_remote_from_is_refused(tmp_path):
    s = st(tmp_path, remote_from=["someone-else"])
    payload = request()
    d = power_remote._decide(s, msg(payload), payload, NOW)
    assert d["applied"] is False and "remote_from" in d["why"]
    assert not (s.state_dir / "power.json").exists()


def test_an_actor_this_install_does_not_allow_is_refused(tmp_path):
    s = st(tmp_path, remote_from=[SIGNER], setters=["devin-overseer"])
    payload = request()
    d = power_remote._decide(s, msg(payload, from_="mallory"), payload, NOW)
    assert d["applied"] is False and "may not set power" in d["why"]
    assert not (s.state_dir / "power.json").exists()


def test_a_stale_request_is_refused_even_when_everything_else_passes(tmp_path):
    s = st(tmp_path, remote_from=[SIGNER])
    stale = (NOW - timedelta(minutes=power_remote.POWER_REQUEST_TTL_MINUTES + 1)).isoformat()
    payload = request()
    d = power_remote._decide(s, msg(payload, at=stale), payload, NOW)
    assert d["applied"] is False and "stale" in d["why"]
    assert not (s.state_dir / "power.json").exists()


def test_remote_unpause_is_approver_only_but_pausing_is_open_to_a_setter(tmp_path):
    s = st(tmp_path, remote_from=[SIGNER], setters=["devin-overseer"])
    pw.set_mode(s, "paused", set_by="cli", now=NOW.astimezone())
    payload = request(mode="low")
    d = power_remote._decide(s, msg(payload, from_="devin-overseer"), payload, NOW)
    assert d["applied"] is False and "un-pausing" in d["why"]
    assert pw.current(s, NOW.astimezone()) == "paused"
    d = power_remote._decide(s, msg(payload, id=2, from_="robert"), payload, NOW)
    assert d["applied"] is True and pw.current(s, NOW.astimezone()) == "low"
    # entering paused remotely IS allowed for a plain setter; only leaving is approver-only
    pw.set_mode(s, "normal", set_by="cli", now=NOW.astimezone())
    payload = request(mode="paused")
    d = power_remote._decide(s, msg(payload, id=3, from_="devin-overseer"), payload, NOW)
    assert d["applied"] is True and pw.current(s, NOW.astimezone()) == "paused"


def test_a_profile_mode_applies_only_when_the_receiver_defines_it(tmp_path):
    """_decide validates against the RECEIVING install's merged mode table: a
    profile in the sender's toml but not this one's is refused exactly like an
    unknown built-in."""
    s = st(tmp_path, remote_from=[SIGNER],
           profiles={"relocate": {"levels": ["liveness", "flow"]}})
    payload = request(mode="relocate")
    d = power_remote._decide(s, msg(payload), payload, NOW)
    assert d["applied"] is True and d["mode"] == "relocate"
    assert pw.current(s, NOW.astimezone()) == "relocate"
    s2 = st(tmp_path / "other", remote_from=[SIGNER])    # this toml lacks the profile
    d = power_remote._decide(s2, msg(payload, id=2), payload, NOW)
    assert d["applied"] is False and "unknown mode" in d["why"]
    assert not (s2.state_dir / "power.json").exists()


# ---- check_inbox: cursor dedup, logging, replies -----------------------------------------

def test_check_inbox_applies_once_and_the_cursor_dedups_the_replay(tmp_path, monkeypatch):
    m = msg(request(), id=5)
    s, read, replies = _inbox(tmp_path, monkeypatch, [m], remote_from=[SIGNER])
    out = power_remote.check_inbox(s, env={}, read=read, now=NOW)
    assert len(out["applied"]) == 1 and out["applied"][0]["id"] == 5
    assert pw.current(s, NOW.astimezone()) == "low"
    # the same messages re-read past the saved cursor: nothing is re-applied
    pw.set_mode(s, "gaming", set_by="cli", now=NOW.astimezone())
    out = power_remote.check_inbox(s, env={}, read=read, now=NOW)
    assert out == {} and pw.current(s, NOW.astimezone()) == "gaming"
    lines = (s.state_dir / power_remote.LOG_FILE).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1                                  # exactly one decision, once


def test_check_inbox_refuses_logs_and_acks_without_writing_power(tmp_path, monkeypatch):
    m = msg(request(), id=7, verified=False)
    s, read, replies = _inbox(tmp_path, monkeypatch, [m], remote_from=[SIGNER])
    out = power_remote.check_inbox(s, env={}, read=read, now=NOW)
    assert out["refused"][0]["id"] == 7 and out["refused"][0]["applied"] is False
    assert not (s.state_dir / "power.json").exists()
    lines = (s.state_dir / power_remote.LOG_FILE).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["applied"] is False
    assert replies[0][0] == 7 and replies[0][1]["applied"] is False   # the refusal ack went out


def test_check_inbox_leaves_other_mail_for_other_readers(tmp_path, monkeypatch):
    s, read, replies = _inbox(tmp_path, monkeypatch, [msg(id=9, text="hello there")],
                              remote_from=[SIGNER])
    out = power_remote.check_inbox(s, env={}, read=read, now=NOW)
    assert out == {} and replies == []
    assert not (s.state_dir / power_remote.LOG_FILE).exists()
    cursor = power_remote._cursor_file(s.state_dir, WATCH)
    assert mc_pair(power_remote._load_json(cursor)["since"]) == (9, "")  # still consumed once


def test_deeply_nested_json_poison_does_not_jam_later_messages(tmp_path, monkeypatch):
    """A deeply nested JSON payload that raises RecursionError should be skipped
    (treated as not-a-power-request), the cursor should advance, and a later
    valid message should be processed."""
    # Create nested JSON that's < 4000 chars but deep enough to trigger RecursionError
    poison = "[" * 1500  # 1500 levels of nesting, short enough but triggers RecursionError
    msgs = [
        msg(id=10, text=poison),  # This will raise RecursionError; should be skipped
        msg(request(), id=11),     # This valid request should be applied
    ]
    s, read, replies = _inbox(tmp_path, monkeypatch, msgs, remote_from=[SIGNER])
    out = power_remote.check_inbox(s, env={}, read=read, now=NOW)
    # Only the valid message (id=11) should be applied; poison (id=10) skipped
    assert len(out["applied"]) == 1 and out["applied"][0]["id"] == 11
    assert pw.current(s, NOW.astimezone()) == "low"
    # Cursor should be at id=11, so re-reading the same messages won't re-apply id=11
    out = power_remote.check_inbox(s, env={}, read=read, now=NOW)
    assert out == {} and pw.current(s, NOW.astimezone()) == "low"
    # Only the valid message should be logged (poison is not a power_request, left for others)
    lines = (s.state_dir / power_remote.LOG_FILE).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1  # only valid request logged
    cursor = power_remote._cursor_file(s.state_dir, WATCH)
    assert mc_pair(power_remote._load_json(cursor)["since"]) == (11, "")  # cursor past both


def test_non_dict_json_payload_is_ignored(tmp_path, monkeypatch):
    """A JSON payload that is not a dict should be treated as not a power_request."""
    msgs = [
        msg(id=12, text=json.dumps(["array", "not", "dict"])),  # Not a dict
        msg(request(), id=13),  # Valid request after
    ]
    s, read, replies = _inbox(tmp_path, monkeypatch, msgs, remote_from=[SIGNER])
    out = power_remote.check_inbox(s, env={}, read=read, now=NOW)
    # Only the valid request (id=13) should be applied
    assert len(out["applied"]) == 1 and out["applied"][0]["id"] == 13
    assert pw.current(s, NOW.astimezone()) == "low"
    # Array payload should NOT be logged (not a power_request)
    # Valid request should be logged
    lines = (s.state_dir / power_remote.LOG_FILE).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1  # only valid request logged
    cursor = power_remote._cursor_file(s.state_dir, WATCH)
    assert mc_pair(power_remote._load_json(cursor)["since"]) == (13, "")  # cursor past both


def test_exception_in_decide_does_not_jam_later_messages(tmp_path, monkeypatch):
    """If _decide raises an exception, it should be logged and skipped,
    and later messages should still be processed."""
    original_decide = power_remote._decide
    def selective_failing_decide(settings, m, payload, now):
        # Only fail for id=14, process normally for id=15
        if m.get("id") == 14:
            raise ValueError("Test exception in _decide")
        return original_decide(settings, m, payload, now)

    msgs = [
        msg(request(), id=14),  # This will fail in _decide
        msg(request(mode="normal"), id=15),  # This should be processed normally
    ]
    s, read, replies = _inbox(tmp_path, monkeypatch, msgs, remote_from=[SIGNER])
    monkeypatch.setattr(power_remote, "_decide", selective_failing_decide)
    out = power_remote.check_inbox(s, env={}, read=read, now=NOW)
    # id=14 fails in _decide but shouldn't jam id=15
    # The exception is caught and logged, id=15 should be in applied
    assert len(out["applied"]) == 1 and out["applied"][0]["id"] == 15
    # Cursor should be at id=15
    cursor = power_remote._cursor_file(s.state_dir, WATCH)
    assert mc_pair(power_remote._load_json(cursor)["since"]) == (15, "")
