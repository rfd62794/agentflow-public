"""`agentflow mailbox triage`: the returning-reader view over the same unread
set - actionable mail printed first, the counts after, and no cursor movement."""

import threading

import pytest

from agentflow_loop import mailbox


@pytest.fixture
def hub(tmp_path):
    store = mailbox.Store(tmp_path / "state" / "mailbox.jsonl")
    server = mailbox.serve(store, "s3cret", "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}", store
    server.shutdown()
    server.server_close()


def test_cli_triage_prints_actionable_first(hub, tmp_path, monkeypatch, capsys):
    hub_url, store = hub
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    tok = tmp_path / "mailbox.token"
    tok.write_text("s3cret\n", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_MAILBOX_HUB", hub_url)
    monkeypatch.setenv("AGENTFLOW_MAILBOX_TOKEN_FILE", str(tok))
    monkeypatch.setenv("AGENTFLOW_AGENT", "devin-overseer")
    # "tobor" has no published signing key: unsigned mail still delivers under strict
    store.send("tobor", "devin-overseer", "beat 1", kind="fyi", topic="beat")
    store.send("tobor", "devin-overseer", "beat 2", kind="fyi", topic="beat")
    store.send("tobor", "devin-overseer", "please act", kind="request")
    store.send("tobor", "devin-overseer", "fyi note")
    from agentflow_loop import cli
    assert cli.main(["mailbox", "triage"]) == 0
    out = capsys.readouterr().out
    assert out.index("please act") < out.index("triage:")   # needs_action before counts
    assert "1 need action" in out and "2 fyi" in out   # 3 fyi, one surfaced per-topic
    # a view, not a consume: the plain read still returns every message
    assert cli.main(["mailbox", "read"]) == 0
    assert "please act" in capsys.readouterr().out
