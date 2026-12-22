"""Agent mailbox: the store's rules, plus real HTTP round trips on 127.0.0.1."""

import json
import socket
import threading
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest

from agentflow_loop import mailbox, mailbox_overflow


@pytest.fixture
def store(tmp_path):
    return mailbox.Store(tmp_path / "state" / "mailbox.jsonl")


@pytest.fixture
def hub(store):
    server = mailbox.serve(store, "s3cret", "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def test_addressed_and_all_messages_reach_only_their_readers(store):
    a = store.send("claude-cloud", "robert-claude-laptop", "PR #97 is yours")
    b = store.send("claude-cloud", "all", "main is green: 2253 passed")
    store.send("devin-overseer", "claude-tower", "not for the laptop")
    assert (a["id"], b["id"]) == (1, 2)
    assert [m["text"] for m in store.inbox("robert-claude-laptop")] == [
        "PR #97 is yours", "main is green: 2253 passed"]
    assert [m["id"] for m in store.inbox("robert-claude-laptop", since=1)] == [2]
    assert [m["from"] for m in store.inbox("claude-tower")] == ["claude-cloud", "devin-overseer"]


def test_the_log_is_bounded_and_ids_keep_rising(tmp_path):
    small = mailbox.Store(tmp_path / "m.jsonl", keep=3)
    for i in range(5):
        small.send("a", "b", f"m{i}")
    assert [m["id"] for m in small.inbox("b")] == [3, 4, 5]
    assert small.send("a", "b", "next")["id"] == 6


@pytest.mark.parametrize("sender,to,text,why", [
    ("Claude Cloud", "b", "hi", "from"), ("a", "../etc", "hi", "to"), ("a", "b", "  ", "empty"),
    pytest.param("a", "b", "x" * (mailbox_overflow.MAX_BODY + 1), "characters",
                 id="oversize"), (None, "b", "hi", "from"),
])
def test_bad_messages_are_refused(store, sender, to, text, why):
    with pytest.raises(mailbox.MailboxError, match=why):
        store.send(sender, to, text)


def test_the_server_fails_closed(store):
    for host in ("0.0.0.0", "::", ""):
        with pytest.raises(mailbox.MailboxError, match="every interface"):
            mailbox.serve(store, "tok", host, 0)
    with pytest.raises(mailbox.MailboxError, match="no token"):
        mailbox.serve(store, "", "127.0.0.1", 0)


def test_send_and_read_round_trip_over_http(hub):
    assert mailbox.send(hub, "s3cret", "claude-cloud", "robert-claude-laptop", "hello") == 1
    msgs = mailbox.read(hub, "s3cret", "robert-claude-laptop")
    assert [(m["from"], m["text"]) for m in msgs] == [("claude-cloud", "hello")]
    # The cursor is a (seq, mid) pair: a bare int reads as (1, ""), and a mid-bearing
    # message is new until the KEY floor passes it - seq no longer hides mid mail.
    assert [m["id"] for m in mailbox.read(hub, "s3cret", "robert-claude-laptop",
                                         since=1)] == [1]
    assert mailbox.read(hub, "s3cret", "robert-claude-laptop",
                        since=(1, msgs[0]["mid"])) == []


def test_a_wrong_token_is_refused_and_nothing_is_stored(hub, store):
    with pytest.raises(mailbox.MailboxError, match="401"):
        mailbox.send(hub, "wrong", "claude-cloud", "all", "spoof")
    with pytest.raises(mailbox.MailboxError, match="401"):
        mailbox.read(hub, "wrong", "claude-cloud")
    assert store.inbox("claude-cloud") == []


def test_a_wrong_token_reads_the_body_before_the_401(hub):
    # The hub must drain the body before refusing, or the socket closes with unread bytes,
    # Windows resets it, and the client reports "hub unreachable" instead of the 401.
    host, port = hub.removeprefix("http://").split(":")
    body = b'{"from": "claude-cloud", "to": "all", "text": "spoof"}'
    with socket.create_connection((host, int(port)), timeout=5) as sock:
        sock.sendall(b"POST /send HTTP/1.0\r\n" + mailbox.TOKEN_HEADER.encode()
                     + b": wrong\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n")
        sock.settimeout(0.5)
        with pytest.raises(socket.timeout):          # still waiting on the body: no early reply
            sock.recv(1024)
        sock.settimeout(5)
        sock.sendall(body)
        assert sock.recv(1024).startswith(b"HTTP/1.0 401")


def test_a_bad_message_over_http_is_a_400_not_a_crash(hub):
    with pytest.raises(mailbox.MailboxError, match="400"):
        mailbox.send(hub, "s3cret", "claude-cloud", "NOT A NAME", "hi")
    assert mailbox.read(hub, "s3cret", "claude-cloud") == []      # server still up


def test_an_unreachable_hub_is_a_clear_error():
    with pytest.raises(mailbox.MailboxError, match="unreachable"):
        mailbox.read("http://127.0.0.1:9", "s3cret", "claude-cloud")


def test_cli_read_keeps_a_cursor_outside_the_repo(hub, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    tok = tmp_path / "mailbox.token"
    tok.write_text("s3cret\n", encoding="utf-8")                # 0600 under the conftest umask
    base = dict(token_file=str(tok), hub=hub, as_="claude-tower")
    mailbox.send(hub, "s3cret", "tobor", "claude-tower", "first")   # unsigned, unknown: delivers
    assert mailbox.main(SimpleNamespace(mailbox_cmd="read", since=None, **base)) == 0
    assert "tobor -> claude-tower: first" in capsys.readouterr().out
    assert mailbox.main(SimpleNamespace(mailbox_cmd="read", since=None, **base)) == 0
    assert "no new messages" in capsys.readouterr().out
    # The cursor file is the (seq, key) pair: a mid message moves only the key floor.
    cursor = json.loads((tmp_path / "home" / ".agentflow"
                         / "mailbox-claude-tower.cursor").read_text())
    assert cursor["seq"] == 0 and cursor["key"].endswith("-unknown")
    assert mailbox.main(SimpleNamespace(mailbox_cmd="send", to="claude-cloud", text="ack",
                                        **base)) == 0
    assert "sent #2 to claude-cloud" in capsys.readouterr().out


def test_cli_takes_hub_token_and_identity_from_the_mailbox_block(hub, tmp_path, monkeypatch,
                                                                  capsys):
    """No flags, no AGENTFLOW_MAILBOX_* env: an install's [mailbox] block is the default,
    the queue actor the name - the agent default the laptop asked for."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    tok = tmp_path / "mailbox.token"
    tok.write_text("s3cret\n", encoding="utf-8")
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f'[mailbox]\nhub_url = ["http://127.0.0.1:9", "{hub}"]\n'
                   f'token_file = "{tok.as_posix()}"\n', encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    monkeypatch.setenv("DQ_ACTOR", "devin-overseer")
    for var in ("AGENTFLOW_AGENT", "AGENTFLOW_MAILBOX_HUB", "AGENTFLOW_MAILBOX_TOKEN_FILE"):
        monkeypatch.delenv(var, raising=False)
    none = dict(token_file=None, hub=None, as_=None, text_file=None)
    assert mailbox.main(SimpleNamespace(mailbox_cmd="send", to="claude-cloud", text="hi",
                                        **none)) == 0                  # the dead hub is skipped
    assert "sent #1 to claude-cloud" in capsys.readouterr().out
    mailbox.send(hub, "s3cret", "tobor", "devin-overseer", "back")   # unsigned, unknown: delivers
    assert mailbox.main(SimpleNamespace(mailbox_cmd="read", since=None, **none)) == 0
    assert "tobor -> devin-overseer: back" in capsys.readouterr().out


def test_cli_send_reads_message_from_text_file(hub, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("DQ_ACTOR", "devin-overseer")
    for var in ("AGENTFLOW_AGENT", "AGENTFLOW_MAILBOX_HUB", "AGENTFLOW_MAILBOX_TOKEN_FILE"):
        monkeypatch.delenv(var, raising=False)
    tok = tmp_path / "mailbox.token"
    tok.write_text("s3cret\n", encoding="utf-8")
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f'[mailbox]\nhub_url = ["{hub}"]\n'
                   f'token_file = "{tok.as_posix()}"\n', encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    msg = tmp_path / "msg.txt"
    msg.write_text("line one\nline two\n", encoding="utf-8")
    none = dict(token_file=None, hub=None, as_=None, text=None)
    assert mailbox.main(SimpleNamespace(mailbox_cmd="send", to="claude-cloud",
                                        text_file=str(msg), **none)) == 0
    assert "sent #1 to claude-cloud" in capsys.readouterr().out
    msgs = mailbox.read(hub, "s3cret", "claude-cloud")
    # the sender's automatic session stamp rides after the file's own text
    assert msgs[0]["text"].startswith("line one\nline two\n[session ")
    assert msgs[0]["text"].count("\n") == 2


def test_cli_send_rejects_both_text_and_text_file(hub, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    tok = tmp_path / "mailbox.token"
    tok.write_text("s3cret\n", encoding="utf-8")
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f'[mailbox]\nhub_url = ["{hub}"]\n'
                   f'token_file = "{tok.as_posix()}"\n', encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    msg = tmp_path / "msg.txt"
    msg.write_text("from file\n", encoding="utf-8")
    none = dict(token_file=None, hub=None, as_=None)
    assert mailbox.main(SimpleNamespace(mailbox_cmd="send", to="claude-cloud", text="from arg",
                                        text_file=str(msg), **none)) == 1
    assert "not both" in capsys.readouterr().out


def _no_identity(tmp_path, monkeypatch, hub, extra=""):
    """A configured hub and token but no AGENTFLOW_AGENT, DQ_ACTOR or dispatch mark."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    tok = tmp_path / "mailbox.token"
    tok.write_text("s3cret\n", encoding="utf-8")
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f'[mailbox]\nhub_url = "{hub}"\n'
                   f'token_file = "{tok.as_posix()}"\n{extra}', encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    for var in ("AGENTFLOW_AGENT", "DQ_ACTOR", "AGENTFLOW_DISPATCHED"):
        monkeypatch.delenv(var, raising=False)
    return dict(token_file=None, hub=None, as_=None)


def test_cli_triage_defaults_to_the_session_actor_and_saves_no_cursor(
        hub, tmp_path, monkeypatch, capsys):
    """No identity anywhere: triage - a view that never writes the cursor - reads as the
    session actor (bare robert-claude: this config names no install) and says so on
    stderr. The cursor file is untouched, so a later named read still sees the mail."""
    none = _no_identity(tmp_path, monkeypatch, hub)
    mailbox.send(hub, "s3cret", "tobor", "robert-claude", "please act", kind="request")
    assert mailbox.main(SimpleNamespace(mailbox_cmd="triage", **none)) == 0
    captured = capsys.readouterr()
    assert "please act" in captured.out
    assert ("reading as robert-claude (defaulted; set AGENTFLOW_AGENT to choose)"
            in captured.err)
    assert not list((tmp_path / "home").rglob("*.cursor"))
    monkeypatch.setenv("AGENTFLOW_AGENT", "robert-claude")
    assert mailbox.main(SimpleNamespace(mailbox_cmd="read", since=None, **none)) == 0
    assert "tobor -> robert-claude: please act" in capsys.readouterr().out


def test_cli_read_without_identity_refuses(hub, tmp_path, monkeypatch, capsys):
    """read saves the cursor, so it never defaults: a bare read must not consume the
    session actor's inbox. It refuses naming what to set, and nothing is consumed."""
    none = _no_identity(tmp_path, monkeypatch, hub)
    mailbox.send(hub, "s3cret", "tobor", "robert-claude", "for you")
    assert mailbox.main(SimpleNamespace(mailbox_cmd="read", since=None, **none)) == 1
    captured = capsys.readouterr()
    assert "set AGENTFLOW_AGENT or DQ_ACTOR" in captured.out
    assert "defaulted" not in captured.err
    assert not list((tmp_path / "home").rglob("*.cursor"))


def test_cli_triage_refuses_the_default_in_a_dispatched_run(
        hub, tmp_path, monkeypatch, capsys):
    """Inside a dispatched run every actor-less run would share one "dispatched" inbox:
    triage refuses instead of defaulting."""
    none = _no_identity(tmp_path, monkeypatch, hub)
    monkeypatch.setenv("AGENTFLOW_DISPATCHED", "1")
    mailbox.send(hub, "s3cret", "tobor", "robert-claude", "shared", kind="request")
    assert mailbox.main(SimpleNamespace(mailbox_cmd="triage", **none)) == 1
    captured = capsys.readouterr()
    assert "no identity" in captured.out and "shared" not in captured.out
    assert "defaulted" not in captured.err


def test_cli_headless_identity_wins_over_the_triage_default(
        hub, tmp_path, monkeypatch, capsys):
    """[mailbox] headless_identity = true resolves first (devin-overseer: no install
    suffix in this config); the session-actor default never replaces it."""
    none = _no_identity(tmp_path, monkeypatch, hub, "headless_identity = true\n")
    mailbox.send(hub, "s3cret", "tobor", "devin-overseer", "for overseer", kind="request")
    mailbox.send(hub, "s3cret", "tobor", "robert-claude", "for robert", kind="request")
    assert mailbox.main(SimpleNamespace(mailbox_cmd="triage", **none)) == 0
    captured = capsys.readouterr()
    assert "for overseer" in captured.out and "for robert" not in captured.out
    assert "defaulted" not in captured.err
    assert mailbox.main(SimpleNamespace(mailbox_cmd="read", since=None, **none)) == 0
    assert "tobor -> devin-overseer: for overseer" in capsys.readouterr().out


def test_cli_send_without_identity_still_refuses(hub, tmp_path, monkeypatch, capsys):
    """The triage default never reaches send: with no AGENTFLOW_AGENT and no DQ_ACTOR a
    send is refused rather than going out as the session actor (impersonation guard)."""
    none = dict(_no_identity(tmp_path, monkeypatch, hub), text_file=None)
    assert mailbox.main(SimpleNamespace(mailbox_cmd="send", to="tobor", text="hi",
                                        **none)) == 1
    assert "no identity" in capsys.readouterr().out
    assert mailbox.read(hub, "s3cret", "tobor") == []


def test_cli_names_what_is_missing(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(tmp_path / "absent.toml"))
    for var in ("AGENTFLOW_AGENT", "AGENTFLOW_MAILBOX_HUB", "AGENTFLOW_MAILBOX_TOKEN_FILE",
                "DQ_ACTOR"):
        monkeypatch.delenv(var, raising=False)
    assert mailbox.main(SimpleNamespace(mailbox_cmd="read", since=None, token_file=None,
                                        hub=None, as_=None)) == 1
    out = capsys.readouterr().out
    assert "set [mailbox] hub_url" in out and "set AGENTFLOW_AGENT or DQ_ACTOR" in out


def test_serve_refuses_without_a_store(tmp_path, monkeypatch, capsys):
    tok = tmp_path / "mailbox.token"
    tok.write_text("s3cret\n", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(tmp_path / "absent.toml"))
    assert mailbox.main(SimpleNamespace(mailbox_cmd="serve", token_file=str(tok), store=None,
                                        bind=None, port=0, hub=None, as_=None)) == 1
    assert "[mailbox] store" in capsys.readouterr().out


# ---- agent addressing (docs/notes/2026-09-24-mailbox-agent-addressing.md) ----------------------

def _tree(store):
    from directive_queue_mcp import ids
    root = ids.current({}, actor="robert-claude-laptop", work_id="agentflow-x")
    child = ids.as_agent(ids.child_env(root, actor="devin-laptop"))
    grand = ids.as_agent(ids.child_env(child, actor="claude-subagent"))
    for a in (root, child, grand):
        store.register({"id": a.id, "parent_id": a.parent_id, "work_id": a.work_id,
                        "actor": a.actor, "install": "personal-laptop"})
    return root, child, grand


def test_agent_and_work_addresses_reach_exactly_their_readers(store):
    root, child, grand = _tree(store)
    store.send("claude-cloud", f"agent:{child.id}", "to the child only")
    store.send("robert-claude-laptop", "work:agentflow-x", "stop, all of you",
               from_agent=root.id, work_id="agentflow-x")
    got = [m["text"] for m in store.inbox("devin-laptop", 0, child.id)]
    assert got == ["to the child only", "stop, all of you"]
    assert [m["text"] for m in store.inbox("claude-subagent", 0, grand.id)] == ["stop, all of you"]
    assert store.inbox("devin-laptop", 0) == []                  # no agent id: actor mail only
    work_msg = store.inbox("claude-subagent", 0, grand.id)[0]
    assert (work_msg["from_agent"], work_msg["work_id"]) == (root.id, "agentflow-x")


def test_an_unknown_agent_is_a_404_not_a_silent_drop(store):
    from directive_queue_mcp import ids
    with pytest.raises(mailbox.NotFound):
        store.send("claude-cloud", f"agent:{ids.new_id()}", "anyone?")


def test_mail_to_an_ended_agent_forwards_once_to_its_parent_then_its_actor(store):
    root, child, grand = _tree(store)
    store.end(grand.id)
    msg = store.send("claude-cloud", f"agent:{grand.id}", "late reply")
    assert (msg["to"], msg["forwarded_from"]) == (f"agent:{child.id}", grand.id)
    store.end(child.id)
    msg = store.send("claude-cloud", f"agent:{grand.id}", "later still")
    assert (msg["to"], msg["forwarded_from"]) == ("claude-subagent", grand.id)


def test_members_lists_live_agents_by_actor(store):
    root, child, grand = _tree(store)
    store.end(grand.id)
    members = store.members()
    assert set(members) == {"robert-claude-laptop", "devin-laptop"}
    assert members["devin-laptop"][0]["parent_id"] == root.id


def test_all_is_rate_limited_to_ten_an_hour_per_sender(store):
    for i in range(mailbox.ALL_PER_WINDOW):
        store.send("claude-cloud", "all", f"news {i}", now=f"2026-09-24T12:{i:02d}:00+00:00")
    with pytest.raises(mailbox.RateLimited, match="10 times"):
        store.send("claude-cloud", "all", "one too many", now="2026-09-24T12:30:00+00:00")
    store.send("devin-overseer", "all", "another sender", now="2026-09-24T12:30:00+00:00")
    # the window slides: once the first falls out of the hour, one more fits
    store.send("claude-cloud", "all", "an hour on", now="2026-09-24T13:00:01+00:00")
    with pytest.raises(mailbox.RateLimited):
        store.send("claude-cloud", "all", "still ten in the hour", now="2026-09-24T13:00:30+00:00")


# ---- courier admission: the `all` window is a live-sender rule only -------------------------

def test_admit_all_ignores_hourly_window(store):
    """The 2026-10-10 429 loop: `admit` measured the hourly window against the
    relayed record's own old `at`, so once a sender had 10 `all` records stored
    every older admission was refused forever. Admission is a courier path -
    the sender was already rate-checked where it posted."""
    for i in range(12):
        store.admit({"from": "claude-cloud", "to": "all", "text": f"news {i}",
                     "at": f"2026-10-10T10:{i:02d}:00+00:00",
                     "mid": f"01ADM{i:021d}-x"})
    msg, is_new = store.admit({"from": "claude-cloud", "to": "all", "text": "older still",
                               "at": "2026-10-10T09:00:00+00:00",
                               "mid": "01ADM000000000000000000012-x"})
    assert is_new and msg["text"] == "older still" and msg["id"] == 13


def test_send_all_window_still_limits_live_senders(store):
    """Unchanged behaviour: a live sender's 11th `all` inside the hour is a 429."""
    for i in range(mailbox.ALL_PER_WINDOW):
        store.send("claude-cloud", "all", f"news {i}", now=f"2026-10-10T15:{i:02d}:00+00:00")
    with pytest.raises(mailbox.RateLimited, match="10 times"):
        store.send("claude-cloud", "all", "one too many", now="2026-10-10T15:30:00+00:00")


def test_later_records_never_count_against_an_older_stamp():
    """`all_window_hits` counts `0 <= age < window_s`: a record dated *after* the
    stamp (clock skew, or a record's own old `at` under admit) has a negative
    age - the old `age < window` check counted those forever."""
    from agentflow_loop.mailbox_admission import all_window_hits
    stamp = "2026-10-10T12:00:00+00:00"
    newer = {"to": "all", "from": "claude-cloud", "at": "2026-10-10T13:00:00+00:00"}
    older = {"to": "all", "from": "claude-cloud", "at": "2026-10-10T11:30:00+00:00"}
    stale = {"to": "all", "from": "claude-cloud", "at": "2026-10-10T10:59:59+00:00"}
    other = {"to": "all", "from": "devin-overseer", "at": "2026-10-10T11:30:00+00:00"}
    direct = {"to": "devin", "from": "claude-cloud", "at": "2026-10-10T11:30:00+00:00"}
    msgs = [newer, older, stale, other, direct]
    assert all_window_hits(msgs, "claude-cloud", stamp, 3600) == [older]


@pytest.mark.parametrize("rec,why", [({"id": "x", "actor": "a"}, "agent id"),
                                     ({"id": "01J8ZQ00000000000000000000", "actor": "A B"}, "actor"),
                                     ({"id": "01J8ZQ00000000000000000000", "actor": "a",
                                       "parent_id": "nope"}, "parent_id")])
def test_bad_registrations_are_refused(store, rec, why):
    with pytest.raises(mailbox.MailboxError, match=why):
        store.register(rec)


def test_the_hub_speaks_agents_members_and_agent_reads_over_http(hub, store, tmp_path, monkeypatch):
    from directive_queue_mcp import ids, mailbox_client as mc
    root = ids.current({}, actor="robert-claude-laptop", work_id="w1")
    child_env = ids.child_env(root, actor="devin-laptop")
    child = ids.as_agent(child_env)
    for a in (root, child):
        mc.register(hub, "s3cret", {"id": a.id, "parent_id": a.parent_id, "work_id": a.work_id,
                                    "actor": a.actor})
    assert set(mc.members(hub, "s3cret")) == {"robert-claude-laptop", "devin-laptop"}
    mc.send(hub, "s3cret", "robert-claude-laptop", f"agent:{child.id}", "yours",
            from_agent=root.id, work_id="w1")
    got = mc.read(hub, "s3cret", "devin-laptop", 0, agent=child.id)
    assert got[0]["text"] == "yours" and got[0]["from_agent"] == root.id
    with pytest.raises(mc.MailboxError, match="404"):
        mc.send(hub, "s3cret", "x", f"agent:{ids.new_id()}", "nobody")
    mc.end_agent(hub, "s3cret", child.id)
    assert set(mc.members(hub, "s3cret")) == {"robert-claude-laptop"}
    for i in range(10):
        mc.send(hub, "s3cret", "claude-cloud", "all", f"news {i}")
    with pytest.raises(mc.MailboxError, match="429"):
        mc.send(hub, "s3cret", "claude-cloud", "all", "twice")


def test_a_child_agent_reads_with_its_own_cursor(hub, tmp_path, monkeypatch):
    from directive_queue_mcp import ids, mailbox_client as mc
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    tok = tmp_path / "t.token"
    tok.write_text("s3cret\n", encoding="utf-8")
    root = ids.current({}, actor="devin-laptop", work_id="w")
    mc.register(hub, "s3cret", {"id": root.id, "actor": "devin-laptop", "work_id": "w"})
    env = {"AGENTFLOW_MAILBOX_HUB": hub, "AGENTFLOW_MAILBOX_TOKEN_FILE": str(tok),
           "AGENTFLOW_AGENT": "devin-laptop", ids.ENV_ID: root.id, ids.ENV_WORK: "w"}
    s = mc.settings(env)
    assert (s.agent_id, s.work_id) == (root.id, "w")
    assert s.cursor_name == f"devin-laptop-{root.id[-6:].lower()}"
    mc.send(hub, "s3cret", "tobor", "work:w", "for the tree")   # unknown sender: unsigned delivers
    assert [m["text"] for m in mc.read_new(s)] == ["for the tree"]
    assert mc.load_cursor("devin-laptop") == (0, "")                   # the actor's is untouched


def _oserror(code):
    return OSError(code, "boom")


def test_serve_waits_for_a_bind_address_that_is_not_up_yet(store, monkeypatch):
    """After a resume the tailnet IP appears after the logon task starts the hub: retry
    with backoff instead of exiting and leaving the collective without mail."""
    import errno
    tries, slept, lines = [], [], []

    def flaky(addr, handler):
        tries.append(addr)
        if len(tries) < 3:
            raise _oserror(errno.EADDRNOTAVAIL)
        return SimpleNamespace(server_address=addr)

    monkeypatch.setattr(mailbox, "_Server", flaky)
    server = mailbox.serve(store, "tok", "100.64.10.1", 8789, wait=300,
                           sleep=slept.append, clock=lambda: 0.0, log=lines.append)
    assert server.server_address == ("100.64.10.1", 8789)
    assert len(tries) == 3 and slept == [2.0, 4.0]
    assert "not up yet" in lines[0]


def test_serve_gives_up_after_the_wait_and_names_tailscale(store, monkeypatch):
    import errno
    now = {"t": 0.0}

    def never(addr, handler):
        raise _oserror(errno.EADDRNOTAVAIL)

    def sleep(seconds):
        now["t"] += seconds

    monkeypatch.setattr(mailbox, "_Server", never)
    with pytest.raises(mailbox.MailboxError, match="Tailscale"):
        mailbox.serve(store, "tok", "100.64.10.1", 8789, wait=10, sleep=sleep,
                      clock=lambda: now["t"], log=lambda line: None)
    assert now["t"] == 10


def test_serve_fails_at_once_when_another_hub_holds_the_port(store, monkeypatch):
    import errno
    slept = []

    def busy(addr, handler):
        raise _oserror(errno.EADDRINUSE)

    monkeypatch.setattr(mailbox, "_Server", busy)
    with pytest.raises(mailbox.MailboxError, match="already in use"):
        mailbox.serve(store, "tok", "127.0.0.1", 8789, wait=300, sleep=slept.append)
    assert slept == []


def test_a_second_hub_on_the_same_port_is_refused(store, hub):
    port = int(hub.rsplit(":", 1)[1])
    with pytest.raises(mailbox.MailboxError, match="already in use|cannot bind"):
        mailbox.serve(store, "s3cret", "127.0.0.1", port)


def test_the_hub_stores_signatures_untouched_under_the_senders_at(hub, store):
    """Relay_Message_Signing: the hub is a courier - it keeps the sender's `at`, `sig` and
    `sigkey` exactly as sent, and re-dates only an `at` it cannot trust."""
    from datetime import datetime, timedelta, timezone

    from directive_queue_mcp import mailbox_client as mc
    at = "2026-09-24T17:00:00+00:00"
    mc.send(hub, "s3cret", "claude-cloud", "claude-tower", "signed", at=at, sig="c2ln",
            sigkey="claude-cloud")
    mc.send(hub, "s3cret", "claude-cloud", "claude-tower", "legacy")
    first, second = store.inbox("claude-tower")
    assert (first["at"], first["sig"], first["sigkey"]) == (at, "c2ln", "claude-cloud")
    assert "sig" not in second and "sigkey" not in second
    now = datetime(2026, 9, 24, 17, 0, tzinfo=timezone.utc)
    assert mailbox.client_at(at, now) == at
    assert mailbox.client_at((now + timedelta(hours=1)).isoformat(), now) is None
    assert mailbox.client_at("2026-09-24T17:00:00", now) is None           # naive
    assert mailbox.client_at("yesterday", now) is None


# ---- presence leases (mcp-entities D2: hello(), hub-scoped, TTL) ---------------------------

_PRESENCE_REC = {"entity": "devin-ide-laptop", "actor": "devin-ide-laptop",
                 "kind": "worker", "install": "personal-laptop",
                 "capabilities": ["queue"]}


def test_upsert_presence_then_presence_round_trips(store):
    row = store.upsert_presence(dict(_PRESENCE_REC))
    assert row["entity"] == "devin-ide-laptop" and row["kind"] == "worker"
    assert row["install"] == "personal-laptop" and row["capabilities"] == ["queue"]
    assert row["hello_at"] and row["lease_expires_at"] > row["hello_at"]
    assert [r["entity"] for r in store.presence()] == ["devin-ide-laptop"]


def test_a_long_capability_is_truncated_not_refused(store):
    """A capability string is bounded like the row's `install` (40 chars):
    twenty of them at arbitrary length would bloat every /presence read.
    Truncate, don't refuse - the short one passes through untouched."""
    row = store.upsert_presence({**_PRESENCE_REC,
                                 "capabilities": ["x" * 200, "queue"]})
    assert row["capabilities"] == ["x" * mailbox.CAPABILITY_MAX_CHARS, "queue"]
    assert store.presence()[0]["capabilities"] == ["x" * mailbox.CAPABILITY_MAX_CHARS,
                                                   "queue"]


def test_a_second_hello_from_the_same_entity_refreshes_not_duplicates(store):
    t0 = "2026-09-28T00:00:00+00:00"
    t1 = "2026-09-28T00:05:00+00:00"
    first = store.upsert_presence(dict(_PRESENCE_REC), now=t0)
    second = store.upsert_presence(dict(_PRESENCE_REC), now=t1)
    rows = store.presence(now=t1)
    assert len(rows) == 1                                    # refreshed, not duplicated
    assert rows[0]["lease_expires_at"] == second["lease_expires_at"]
    assert second["lease_expires_at"] > first["lease_expires_at"]


def test_a_lapsed_lease_drops_the_row_within_one_ttl_window(store):
    """The spec's D2 acceptance, second half - an injected clock, never time.sleep."""
    t0 = "2026-09-28T00:00:00+00:00"
    store.upsert_presence({**_PRESENCE_REC, "ttl_s": 60}, now=t0)
    assert [r["entity"] for r in store.presence(now="2026-09-28T00:00:30+00:00")] == [
        "devin-ide-laptop"]                                  # still live mid-window
    assert store.presence(now="2026-09-28T00:01:01+00:00") == []
    assert store._load_presence() == {}                      # the file shrank with it


def test_presence_over_http_round_trips(hub):
    body = json.dumps(_PRESENCE_REC).encode("utf-8")
    req = urllib.request.Request(hub + "/presence", data=body, method="POST",
                                 headers={mailbox.TOKEN_HEADER: "s3cret"})
    with urllib.request.urlopen(req, timeout=5) as resp:
        assert resp.status == 201
        row = json.loads(resp.read())["presence"]
    assert row["entity"] == "devin-ide-laptop" and row["lease_expires_at"]
    req = urllib.request.Request(hub + "/presence",
                                 headers={mailbox.TOKEN_HEADER: "s3cret"})
    with urllib.request.urlopen(req, timeout=5) as resp:
        rows = json.loads(resp.read())["presence"]
    assert [r["entity"] for r in rows] == ["devin-ide-laptop"]


def test_a_bad_kind_over_http_is_a_400_not_a_crash(hub):
    body = json.dumps({**_PRESENCE_REC, "kind": "rogue"}).encode("utf-8")
    req = urllib.request.Request(hub + "/presence", data=body, method="POST",
                                 headers={mailbox.TOKEN_HEADER: "s3cret"})
    with pytest.raises(urllib.error.HTTPError) as err:
        urllib.request.urlopen(req, timeout=5)
    assert err.value.code == 400
    req = urllib.request.Request(hub + "/presence",          # server still up
                                 headers={mailbox.TOKEN_HEADER: "s3cret"})
    with urllib.request.urlopen(req, timeout=5) as resp:
        assert json.loads(resp.read())["presence"] == []


def test_presence_requires_the_hub_token(hub, store):
    body = json.dumps(_PRESENCE_REC).encode("utf-8")
    for headers in ({}, {mailbox.TOKEN_HEADER: "wrong"}):
        req = urllib.request.Request(hub + "/presence", data=body, method="POST",
                                     headers=headers)
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(req, timeout=5)
        assert err.value.code == 401
        req = urllib.request.Request(hub + "/presence", headers=headers)
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(req, timeout=5)
        assert err.value.code == 401
    assert store.presence() == []                            # nothing was stored


# ---- install-scoped addresses (docs/identity/<install>.actors widens the inbox) --------------

def _repo_with_actors(tmp_path, files):
    """A tmp checkout: <repo>/docs/identity/<install>.actors per {install: [names]}."""
    repo = tmp_path / "repo"
    directory = repo / "docs" / "identity"
    directory.mkdir(parents=True)
    for install, names in files.items():
        (directory / f"{install}.actors").write_text(
            "\n".join([install, *names]) + "\n", encoding="utf-8")
    return repo


def test_inbox_widens_to_every_name_the_install_declares(store, tmp_path):
    """The §1 bug: mail to devin-tower-overseer stored fine but the overseer's read
    matched only its session actor. `install` widens wanted to the file's whole
    declared set - scoped overseers and dispatched-run names included."""
    repo = _repo_with_actors(tmp_path, {"tower-b": ["devin-tower-overseer",
                                                     "devin-tower-b"],
                                        "personal-laptop": ["devin-laptop-overseer"]})
    store.send("claude-cloud", "devin-tower-overseer", "tower ack")
    store.send("claude-cloud", "devin-tower-b", "run mail")
    store.send("claude-cloud", "devin-laptop-overseer", "laptop's")
    got = store.inbox("devin-overseer", install="tower-b", repo=repo)
    assert [m["to"] for m in got] == ["devin-tower-overseer", "devin-tower-b"]
    got = store.inbox("devin-overseer", install="personal-laptop", repo=repo)
    assert [m["to"] for m in got] == ["devin-laptop-overseer"]
    assert store.inbox("devin-overseer") == []               # no install: exactly today's


def test_inbox_install_with_no_actors_file_widens_by_the_literal(store, tmp_path):
    repo = _repo_with_actors(tmp_path, {"tower-b": ["devin-tower"]})
    store.send("claude-cloud", "ghost-install", "hi")
    store.send("claude-cloud", "tower-b", "declared")
    got = store.inbox("x", install="ghost-install", repo=repo)
    assert [m["text"] for m in got] == ["hi"]                # actors()'s floor: {install}


def test_send_refuses_a_name_no_install_declares(store, tmp_path):
    """The send-side half: claude-laptop-overseer once stored as a dead letter. Now a
    name no *.actors file claims - and no roster or live presence actor owns - fails
    loudly; declared names and roster/presence actors store as before."""
    from directive_queue_mcp import ids
    repo = _repo_with_actors(tmp_path, {"tower-b": ["devin-tower"]})
    with pytest.raises(mailbox.MailboxError, match="no install declares nobody-here"):
        store.send("claude-cloud", "nobody-here", "hi", repo=repo)
    store.send("claude-cloud", "devin-tower", "declared name", repo=repo)
    store.register({"id": ids.new_id(), "actor": "ended-runner"})
    store.send("claude-cloud", "ended-runner", "roster actor", repo=repo)
    store.upsert_presence(dict(_PRESENCE_REC))
    store.send("claude-cloud", "devin-ide-laptop", "live presence actor", repo=repo)
    store.upsert_presence({**_PRESENCE_REC, "entity": "gone", "actor": "gone-actor",
                           "ttl_s": 30}, now="2026-09-28T00:00:00+00:00")
    with pytest.raises(mailbox.MailboxError, match="no install declares gone-actor"):
        store.send("claude-cloud", "gone-actor", "hi", repo=repo,
                   now="2026-09-28T00:01:00+00:00")           # a lapsed lease is not live
    assert [m["text"] for m in store.inbox("devin-tower")] == ["declared name"]


def test_the_send_guard_leaves_all_agent_and_work_addresses_alone(store, tmp_path):
    from directive_queue_mcp import ids
    repo = _repo_with_actors(tmp_path, {"tower-b": ["devin-tower"]})
    store.send("claude-cloud", "all", "news", repo=repo)
    store.send("claude-cloud", "work:w1", "for the tree", repo=repo)
    with pytest.raises(mailbox.NotFound):                    # an unknown agent: still 404
        store.send("claude-cloud", f"agent:{ids.new_id()}", "?", repo=repo)
    assert [m["to"] for m in store.inbox("x")] == ["all"]


def test_install_param_and_the_send_guard_over_http(hub):
    """/inbox?...&install=<i> carries the widening; /send refuses the undeclared name.
    The hub checks the checkout's own docs/identity, so the committed files stand in."""
    from directive_queue_mcp import mailbox_client as mc
    mc.send(hub, "s3cret", "claude-cloud", "devin-tower-overseer", "scoped")
    assert mc.read(hub, "s3cret", "devin-overseer") == []
    got = mc.read(hub, "s3cret", "devin-overseer", install="tower-b")
    assert [m["text"] for m in got] == ["scoped"]
    with pytest.raises(mc.MailboxError, match="no install declares not-a-declared-name"):
        mc.send(hub, "s3cret", "claude-cloud", "not-a-declared-name", "hi")


def test_read_as_current_includes_mail_sent_to_old_name(store, tmp_path):
    """The rename flow the alias file exists for: `old-name` was declared, got mail,
    then the install renamed it to `devin-new`. Reading as the new name still
    matches the old-addressed history - the send-side redirect alone would strand
    it. (docs/identity/mailbox.aliases, Mailbox_Alias_Routing)"""
    repo = _repo_with_actors(tmp_path, {"tower-b": ["old-name"]})
    store.send("claude-cloud", "old-name", "pre-rename mail", repo=repo)
    store.send("claude-cloud", "tower-b", "unrelated", repo=repo)
    (repo / "docs" / "identity" / "tower-b.actors").write_text(
        "tower-b\ndevin-new\n", encoding="utf-8")
    (repo / "docs" / "identity" / "mailbox.aliases").write_text(
        "old-name -> devin-new\n", encoding="utf-8")
    got = store.inbox("devin-new", repo=repo)
    assert [m["text"] for m in got] == ["pre-rename mail"]
    assert [m["to"] for m in store.inbox("old-name", repo=repo)] == ["old-name"]
    assert [m["text"] for m in store.inbox("tower-b", repo=repo)] == ["unrelated"]


# ---- boundary schema (boundary 2b: writes strict, reads loud) ------------------------------

def test_a_stored_message_carries_the_schema_version(store):
    msg = store.send("claude-cloud", "all", "typed now")
    assert msg["schema_version"] == 1
    assert store.inbox("all")[0]["schema_version"] == 1      # and it survives the JSONL round trip


def test_a_bad_send_body_is_a_400_naming_the_field(hub):
    """/send validates the body through mailbox_schema.SendRequest before store.send's
    hand checks - `text: 5` used to land on 'text is empty'; now the model names it."""
    body = json.dumps({"from": "claude-cloud", "to": "x", "text": 5}).encode("utf-8")
    req = urllib.request.Request(hub + "/send", data=body, method="POST",
                                 headers={mailbox.TOKEN_HEADER: "s3cret"})
    with pytest.raises(urllib.error.HTTPError) as err:
        urllib.request.urlopen(req, timeout=5)
    assert err.value.code == 400
    assert json.loads(err.value.read())["error"].startswith("send body invalid: text:")


def test_the_queue_package_owns_the_same_max_text():
    """MAX_TEXT is duplicated in mailbox_schema (queue never imports loop) - this is
    the drift check so the two constants can never disagree."""
    from directive_queue_mcp import mailbox_schema
    assert mailbox_schema.MAX_TEXT == mailbox.MAX_TEXT


# ---- /health proves the code the hub serves (Hub_And_MCP_Staleness 3.1) -------

def test_health_reports_the_commit_started_at_and_listener_state(hub, monkeypatch):
    """The 2026-09-28 gap: a hub serving day-old code looked healthy to every peer
    because /health answered only {"ok": true}."""
    import re
    from datetime import datetime
    from agentflow_loop import mailbox_mcp
    monkeypatch.setitem(mailbox_mcp._STATUS, "state", "down")
    monkeypatch.setitem(mailbox_mcp._STATUS, "last", "")
    with urllib.request.urlopen(hub + "/health", timeout=5) as resp:
        data = json.loads(resp.read())
    assert data["ok"] is True
    assert re.fullmatch(r"[0-9a-f]{40}", data["code_commit"])
    assert datetime.fromisoformat(data["started_at"])
    assert data["mcp_listener"] == {"state": "down", "last": ""}
    # nothing sensitive: no token, no paths, no config block
    assert "token" not in data and "bind" not in data


def test_health_reports_the_listener_last_say_line(hub, monkeypatch):
    """A dead or retrying queue-MCP thread leaves its last _say line and
    state=down in /health - the silent death under pythonw."""
    from agentflow_loop import mailbox_mcp
    monkeypatch.setitem(mailbox_mcp._STATUS, "state", "down")
    monkeypatch.setitem(mailbox_mcp._STATUS, "last", "")
    mailbox_mcp._say("queue MCP on http://x:8790/mcp stopped: boom")
    with urllib.request.urlopen(hub + "/health", timeout=5) as resp:
        data = json.loads(resp.read())
    assert data["mcp_listener"]["state"] == "down"
    assert "stopped: boom" in data["mcp_listener"]["last"]
    monkeypatch.setitem(mailbox_mcp._STATUS, "state", "up")
    with urllib.request.urlopen(hub + "/health", timeout=5) as resp:
        assert json.loads(resp.read())["mcp_listener"]["state"] == "up"


def test_wait_for_commit_polls_until_the_hub_reports_the_target():
    reads = iter([{}, {"code_commit": "old"}, {"code_commit": "new"}])
    slept = []
    got = mailbox.wait_for_commit("http://hub", "new", read=lambda h: next(reads),
                                  sleep=slept.append, gap=0.01)
    assert got == "new" and len(slept) == 3


def test_wait_for_commit_returns_the_last_seen_sha_when_it_never_arrives():
    slept = []
    got = mailbox.wait_for_commit("http://hub", "new",
                                  read=lambda h: {"code_commit": "old"},
                                  sleep=slept.append, tries=4, gap=0)
    assert got == "old" and slept == [0.0] * 4


# ---- the deterministic mid for mid-less mail (Mailbox_Deterministic_Mid) -------------------

_MIDLESS = {"at": "2026-09-25T10:00:00+00:00", "from": "claude-cloud",
            "to": "robert-claude-laptop", "text": "legacy line"}


def test_deterministic_mid_is_stable_and_ulid_shaped():
    """Same record in, same mid out; ULID-shaped with the marker at the END - a
    `legacy-` prefix would sort above every ULID and read as new forever."""
    import re
    from agentflow_loop import mailbox_mid
    mid = mailbox_mid.deterministic_mid(_MIDLESS)
    assert mid == mailbox_mid.deterministic_mid(dict(_MIDLESS))
    assert re.fullmatch(r"[0-9A-HJKMNP-TV-Z]{26}-legacy", mid)
    for key, value in (("at", "2026-09-25T11:00:00+00:00"), ("from", "devin-laptop"),
                       ("to", "claude-tower"), ("text", "different text")):
        assert mailbox_mid.deterministic_mid({**_MIDLESS, key: value}) != mid


def test_deterministic_mid_sorts_by_at():
    """The time prefix is the record's own `at`: a Sep 25 record sorts below a mid
    minted today, and an `at` that cannot be parsed encodes time 0 - below both."""
    from directive_queue_mcp import ids
    from agentflow_loop import mailbox_mid
    fresh = ids.new_id()
    old = mailbox_mid.deterministic_mid(_MIDLESS)
    assert old < fresh
    broken = mailbox_mid.deterministic_mid({**_MIDLESS, "at": "not a date"})
    assert broken < old and broken < fresh


def test_admit_midless_twice_is_one_message(tmp_path):
    """The 2026-10-10 re-admission: a reset or trimmed hub re-admitted a mid-less
    line under a fresh ULID and every reader saw it as new. The mid comes from the
    record now, so the re-admit lands on the identical mid."""
    store = mailbox.Store(tmp_path / "mailbox.jsonl", install="personal-laptop")
    first, new = store.admit(dict(_MIDLESS))
    assert new and first["mid"].endswith("-legacy")
    store.path.write_text("", encoding="utf-8")              # the hub's store was reset
    second, new = store.admit(dict(_MIDLESS))
    assert new and second["mid"] == first["mid"]


def test_admit_dedupes_on_content_across_mids(tmp_path):
    """The hub holds the message under a hub-minted mid; the same at/from/to/text
    admitted under any other mid - or none - returns the held copy and stores nothing."""
    store = mailbox.Store(tmp_path / "mailbox.jsonl", install="personal-laptop")
    held = store.send("claude-cloud", "robert-claude-laptop", "legacy line",
                      now=_MIDLESS["at"])
    for rec in ({**_MIDLESS, "mid": "01DIFFERENT000000000AA-other"},
                dict(_MIDLESS)):
        got, new = store.admit(rec)
        assert not new and got["id"] == held["id"]
    assert len(store.messages()) == 1


def test_two_hubs_converge_on_one_mid(tmp_path):
    """Two installs admitting the same legacy relay line mint the same mid - the
    relay file is never rewritten for them to agree."""
    a = mailbox.Store(tmp_path / "a.jsonl", install="install-a")
    b = mailbox.Store(tmp_path / "b.jsonl", install="install-b")
    ma, _ = a.admit(dict(_MIDLESS))
    mb, _ = b.admit(dict(_MIDLESS))
    assert ma["mid"] == mb["mid"] and ma["mid"].endswith("-legacy")


# ---- a re-stamped `at` stores unsigned, not forged (Mailbox_Producer_Hygiene) --------------

def _signing_install(tmp_path, name, repo, actors=()):
    """An install with both key pairs published into `repo` plus its declared-actors
    file (docs/identity/<name>.actors); returns (key paths, env for mailbox_client)."""
    from directive_queue_mcp import identity
    state = tmp_path / f"{name}-state"
    identity.publish(identity.init(state, name), repo)
    (repo / "docs" / "identity" / f"{name}.actors").write_text(
        "\n".join([name, *actors]) + "\n", encoding="utf-8")
    cfg = tmp_path / f"{name}.toml"
    cfg.write_text(f'[install]\nname = "{name}"\nstate_dir = "{state.as_posix()}"\n',
                   encoding="utf-8")
    return identity.paths(state, name), {"AGENTFLOW_CONFIG": str(cfg)}


def test_restamped_at_reads_unsigned_not_false(tmp_path, store):
    """A signed send whose `at` client_at rejects gets the hub's own stamp; the
    signature over the sender's `at` can then never verify - keep_signature drops
    it, so the record is honest unsigned mail, not a False mark."""
    from datetime import datetime, timedelta, timezone
    from directive_queue_mcp import identity
    repo = tmp_path / "ids"
    p, _env = _signing_install(tmp_path, "personal-laptop", repo, actors=["claude-cloud"])
    known = identity.signers(repo)
    text = "skewed hello"
    skewed = (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat(timespec="seconds")
    sig = identity.sign(identity.canonical({"at": skewed, "from": "claude-cloud",
                                            "to": "devin-laptop", "text": text}),
                        p.sign_key)
    assert mailbox.client_at(skewed) is None                 # >10 min ahead: rejected
    msg = store.send("claude-cloud", "devin-laptop", text, mailbox.client_at(skewed),
                     sig=sig, sigkey="personal-laptop")
    assert "sig" not in msg and "sigkey" not in msg
    assert identity.verdict(msg, known, repo) == "unsigned"
    # what it read as before keep_signature: the kept sig verifies nothing - False
    assert identity.verdict({**msg, "sig": sig, "sigkey": "personal-laptop"},
                            known, repo) is False
    # control: an acceptable `at` keeps its signature and verifies
    at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    sig = identity.sign(identity.canonical({"at": at, "from": "claude-cloud",
                                            "to": "devin-laptop", "text": text}),
                        p.sign_key)
    good = store.send("claude-cloud", "devin-laptop", text, mailbox.client_at(at),
                      sig=sig, sigkey="personal-laptop")
    assert identity.verdict(good, known, repo) is True


def test_forensic_replay_of_the_bad_signature_senders(tmp_path, store):
    """The stored shape of hub ids 685862/686134/686157, replayed hermetically (the
    fixture is a dict, never the live store): signed mail from robert-claude-laptop
    under personal-laptop's key whose stored `at` is the hub's re-stamp - the client's
    `at` was rejected by client_at but its `sig` kept, so nothing authenticates.
    Hypothesis the fixture reproduces: a sender clock >10 minutes ahead (or a naive
    timestamp) -> hub re-stamp + kept sig -> the False the deep-dive measured."""
    from datetime import datetime, timedelta, timezone
    from directive_queue_mcp import identity, mailbox_client as mc
    repo = tmp_path / "ids"
    p, env = _signing_install(tmp_path, "personal-laptop", repo,
                              actors=["robert-claude-laptop"])
    state_dir = tmp_path / "st"
    refetch = lambda r: None                                  # hermetic: never a real fetch
    text = "#171 verified on the laptop"
    fixture = {"id": 685862, "mid": "01J0TEST0000000000000000AA-personal-laptop",
               "at": "2026-09-28T09:14:00+00:00", "from": "robert-claude-laptop",
               "to": "claude-cloud", "text": text, "kind": "fyi",
               "sigkey": "personal-laptop", "schema_version": 1}
    naive = datetime.now(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")
    skewed = (datetime.now(timezone.utc) + timedelta(minutes=11)).isoformat(timespec="seconds")
    for label, bad_at in (("skewed", skewed), ("naive", naive)):
        sig = identity.sign(identity.canonical({"at": bad_at,
                                                "from": "robert-claude-laptop",
                                                "to": "claude-cloud", "text": text}),
                            p.sign_key)
        assert mailbox.client_at(bad_at) is None, label        # the hub re-stamps it
        before = {**fixture, "sig": sig}                       # kept sig + re-stamped at
        assert mc.mark([before], repo=repo, state_dir=state_dir,
                       refetch=refetch)[0]["verified"] is False, label
        stored = store.send("robert-claude-laptop", "claude-cloud", text,
                            mailbox.client_at(bad_at), sig=sig, sigkey="personal-laptop")
        assert "sig" not in stored, label                      # after the fix: honest
        assert mc.mark([stored], repo=repo, state_dir=state_dir,
                       refetch=refetch)[0]["verified"] == "unsigned", label
    # control: the sender path with a clean `at` signs, stores and verifies True
    signed = mc.signature("robert-claude-laptop", "claude-cloud", text, env=env)
    stored = store.send("robert-claude-laptop", "claude-cloud", text,
                        mailbox.client_at(signed["at"]),
                        sig=signed["sig"], sigkey=signed["sigkey"])
    assert mc.mark([stored], repo=repo, state_dir=state_dir,
                   refetch=refetch)[0]["verified"] is True


# ---- overflow mail on the hub road (Mailbox_Overflow) --------------------------------------

def test_hub_send_100000_chars_ok_and_100001_refused(hub, store):
    """The /send contract: a 100000-char body travels as head + overflow_text and the
    full text verifies out of <store>/mailbox-overflow/<mid>.txt; one char more and
    the boundary schema refuses before the store is touched."""
    from directive_queue_mcp import mailbox_client as mc
    full = "z" * mailbox_overflow.MAX_BODY
    mc.send(hub, "s3cret", "claude-cloud", "claude-tower", full[:3500],
            overflow_text=full)
    msg = store.inbox("claude-tower")[0]
    assert msg["text"] == full[:3500]
    assert msg["overflow"]["length"] == mailbox_overflow.MAX_BODY
    body = mailbox_overflow.load(store.path.parent / mailbox_overflow.DIRNAME,
                                 msg["mid"], msg["overflow"])
    assert body == full
    with pytest.raises(mc.MailboxError, match="refused"):
        mc.send(hub, "s3cret", "claude-cloud", "claude-tower", "q" * 3500,
                overflow_text="q" * (mailbox_overflow.MAX_BODY + 1))


def test_legacy_message_without_overflow_reads_unchanged(hub):
    """Ordinary mail gains nothing: no overflow key materialises on the read side."""
    from directive_queue_mcp import mailbox_client as mc
    mailbox.send(hub, "s3cret", "claude-cloud", "claude-tower", "plain")
    msgs = mc.mark(mc.read(hub, "s3cret", "claude-tower"), strict=False)
    assert msgs[0]["text"] == "plain" and "overflow" not in msgs[0]


def test_signature_verifies_over_head_text(tmp_path, store):
    """A 6000-char send signs the 3500-char head and nothing else: canonical() sees
    the stored at/from/to/text, so the signature verifies True while the unsigned
    overflow ref can change nothing that was signed."""
    from directive_queue_mcp import mailbox_client as mc
    repo = tmp_path / "ids"
    p, env = _signing_install(tmp_path, "personal-laptop", repo,
                              actors=["claude-cloud"])
    state_dir = tmp_path / "st"
    refetch = lambda r: None                                  # hermetic: never a real fetch
    full = "y" * 6000
    signed = mc.signature("claude-cloud", "devin-laptop",
                          mailbox_overflow.split(full)[0], env=env)
    stored = store.send("claude-cloud", "devin-laptop", full[:3500],
                        mailbox.client_at(signed["at"]), sig=signed["sig"],
                        sigkey=signed["sigkey"], overflow_text=full)
    assert stored["text"] == full[:3500]
    assert stored["overflow"]["length"] == 6000
    assert mc.mark([stored], repo=repo, state_dir=state_dir,
                   refetch=refetch)[0]["verified"] is True
