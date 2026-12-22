"""The queue MCP `mailbox_send` carries the same automatic session stamp and lease check as
the CLI (agentflow_loop.session_stamp), once, before signing. No hub, no network: the signing
and send seams are faked and the lease lives in tmp_path."""

import os
import types

import pytest

from agentflow_loop import mailbox_relay as mr
from agentflow_loop import session_identity as si
from agentflow_loop import session_stamp
from directive_queue_mcp import mailbox_client as mc
from directive_queue_mcp import server


def sess(client="claude-code", sid="aaaaaaaa", pid=None):
    return si.Session(client, sid, os.getpid() if pid is None else pid, 1000.0)


@pytest.fixture
def wired(tmp_path, monkeypatch):
    monkeypatch.setattr(session_stamp, "session_state_dir", lambda: tmp_path)
    monkeypatch.delenv("AGENTFLOW_SESSION_STRICT", raising=False)
    monkeypatch.setattr(si, "derive", lambda *a, **k: sess())
    monkeypatch.setattr(server.service, "observer_denied", lambda: None)
    monkeypatch.setattr(mc, "settings", lambda actor=None: types.SimpleNamespace(
        agent="robert-claude-tower", problems=[], hubs=[], token_file=""))
    monkeypatch.setattr(mc, "config_block", lambda *a, **k: {})
    sent = []
    kinds = []
    monkeypatch.setattr(mr, "send_any", lambda s, block, to, text, **kw:
                        sent.append(text) or kinds.append(kw.get("kind")) or ("hub", 9, ""))
    return types.SimpleNamespace(sent=sent, dir=tmp_path, kinds=kinds)


def test_mcp_send_is_stamped_and_takes_the_lease(wired):
    out = server.mailbox_send("claude-cloud", "hello")
    assert out["sent"] == 9
    assert wired.sent == [f"hello\n[session {sess().label}]"]
    assert si.read_lease(wired.dir, "robert-claude-tower")["holder"]["client"] == "claude-code"


def test_mcp_send_is_not_stamped_twice(wired):
    stamped = f"hello\n[session {sess().label}]"
    server.mailbox_send("claude-cloud", stamped)
    assert wired.sent == [stamped]


def test_second_session_warns_and_prefixes_but_still_sends(wired, monkeypatch, capsys):
    server.mailbox_send("claude-cloud", "first")
    monkeypatch.setattr(si, "derive", lambda *a, **k: sess("claude-desktop", "", 200))
    out = server.mailbox_send("claude-cloud", "second")
    assert out["sent"] == 9
    assert wired.sent[-1].startswith("[2nd session on robert-claude-tower")
    assert "WARNING: 2nd session" in capsys.readouterr().err


def test_a_lease_write_failure_never_breaks_the_send(wired, monkeypatch):
    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(si, "_write", boom)
    out = server.mailbox_send("claude-cloud", "still goes")
    assert out["sent"] == 9 and "still goes" in wired.sent[0]


def test_an_identity_crash_sends_the_text_unchanged(wired, monkeypatch):
    monkeypatch.setattr(si, "derive", lambda *a, **k: 1 / 0)
    assert server.mailbox_send("claude-cloud", "plain")["sent"] == 9
    assert wired.sent == ["plain"]


def test_strict_refuses_only_when_opted_in(wired, monkeypatch):
    server.mailbox_send("claude-cloud", "first")
    monkeypatch.setattr(si, "derive", lambda *a, **k: sess("claude-desktop", "", 200))
    assert server.mailbox_send("claude-cloud", "ok")["sent"] == 9      # default: warn only
    monkeypatch.setenv("AGENTFLOW_SESSION_STRICT", "1")
    out = server.mailbox_send("claude-cloud", "no")
    assert "refusing to send" in out["error"] and len(wired.sent) == 2


def test_mcp_send_answers_format_notes_only_when_the_text_departs(wired):
    """docs/MAIL_FORMATS.md: advisory notes ride the answer; the send is unchanged."""
    out = server.mailbox_send("claude-cloud", "plain words")
    assert out["sent"] == 9 and out["format_doc"] == "docs/MAIL_FORMATS.md"
    assert any("no agentflow/1 block" in n for n in out["format"])
    typed = "```agentflow/1\ntype: status\nstate: idle\n```"
    out = server.mailbox_send("claude-cloud", typed)
    assert out["sent"] == 9 and "format" not in out
    assert wired.sent[-1].startswith(typed)


def test_mcp_typed_send_with_no_kind_takes_the_blocks_kind(wired):
    """A typed answer sent with kind "" must not be stored as fyi (mail_fold folds fyi)."""
    answer = "```agentflow/1\ntype: answer\nre: mm-1\na: yes\n```"
    out = server.mailbox_send("claude-cloud", answer)
    assert wired.kinds[-1] == "handoff" and "format" not in out
    out = server.mailbox_send("claude-cloud", answer, kind="fyi")    # explicit wins, noted
    assert wired.kinds[-1] == "fyi"
    assert any("is kind handoff" in n for n in out["format"])
