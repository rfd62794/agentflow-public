"""Grok Bot as a mailbox-addressable agent: real git against a local bare relay remote."""

import json
import subprocess

import pytest

from agentflow_loop import grokbot_adapter as ga
from agentflow_loop import mailbox_relay as mr
from agentflow_loop.cli_commands import grokbot as cli


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


@pytest.fixture
def remote(tmp_path):
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", str(origin))
    return origin


def clone(tmp_path, remote, name):
    path = tmp_path / name
    git(tmp_path, "clone", "-q", str(remote), str(path))
    git(path, "config", "user.email", "t@example.invalid")
    git(path, "config", "user.name", "t")
    return path


@pytest.fixture
def claude(tmp_path, remote):
    return mr.Branch(clone(tmp_path, remote, "claude"))


@pytest.fixture
def grok(tmp_path, remote):
    return mr.Branch(clone(tmp_path, remote, "grok"))


# ---- the envelope ----------------------------------------------------------------------

def test_format_and_parse_round_trip():
    text = ga.format_message("01ABCDEFGH-cloud", "working", "on it\nsecond line")
    info = ga.parse_message({"text": text, "mid": "m1"})
    assert info == {"call_id": "01ABCDEFGH-cloud", "status": "working",
                    "body": "on it\nsecond line", "headed": True}


def test_plain_request_mail_is_a_call_keyed_by_its_mid():
    info = ga.parse_message({"text": "please look at X", "mid": "m-1", "kind": "request"})
    assert (info["call_id"], info["status"], info["headed"]) == ("m-1", "request", False)


def test_plain_fyi_mail_is_never_a_call():
    assert ga.parse_message({"text": "weather", "mid": "m-2", "kind": "fyi"})["status"] == "fyi"


def test_bad_status_and_empty_body_are_refused():
    with pytest.raises(ga.GrokbotError):
        ga.format_message("01ABCDEFGH-cloud", "bogus", "x")
    with pytest.raises(ga.GrokbotError):
        ga.format_message("01ABCDEFGH-cloud", "done", "   ")


def test_callers_default_to_claude_actors_and_config_overrides():
    assert ga.is_trusted("claude-cloud") and ga.is_trusted("robert-claude-laptop")
    assert not ga.is_trusted("devin-overseer")
    assert ga.callers_from({"callers": ["devin-*"]}) == ("devin-*",)
    assert ga.callers_from({}) == ga.DEFAULT_CALLERS


# ---- the conversation over a real relay ------------------------------------------------

def test_claude_calls_grokbot_and_grokbot_answers(claude, grok):
    call_id = ga.open_call(claude, "claude-cloud", "grokbot", "summarize the CRM status")
    calls = ga.pending(grok, "grokbot")
    assert [c["call_id"] for c in calls] == [call_id]
    assert calls[0]["from"] == "claude-cloud" and calls[0]["trusted"] is True
    assert calls[0]["body"] == "summarize the CRM status"

    ga.reply(grok, "grokbot", call_id, "working", "reading the repo")
    assert [c["call_id"] for c in ga.pending(grok, "grokbot")] == [call_id]   # still open
    ga.reply(grok, "grokbot", call_id, "done", "CRM: schema + importer landed")
    assert ga.pending(grok, "grokbot") == []                                  # closed

    got = ga.replies(claude, "claude-cloud", call_id)
    assert [(r["status"], r["from"]) for r in got] == [("working", "grokbot"),
                                                       ("done", "grokbot")]
    assert got[-1]["body"] == "CRM: schema + importer landed"


def test_replies_share_the_call_topic_and_type_closing_mail_as_verdict(claude, grok):
    call_id = ga.open_call(claude, "claude-cloud", "grokbot", "do a thing")
    ga.reply(grok, "grokbot", call_id, "done", "ok")
    line = [r for r in mr.relay_inbox_lines(claude, "claude-cloud")][-1]
    assert line["topic"] == ga.topic_for(call_id) and line["kind"] == "verdict"


def test_plain_request_mail_gets_answered_too(claude, grok):
    mr.relay_send(claude, "claude-cloud", "grokbot", "plain ask", kind="request",
                  mid="plain-0001-cloud")
    assert [c["call_id"] for c in ga.pending(grok, "grokbot")] == ["plain-0001-cloud"]
    ga.reply(grok, "grokbot", "plain-0001-cloud", "done", "answered")
    assert ga.pending(grok, "grokbot") == []
    assert ga.replies(claude, "claude-cloud", "plain-0001-cloud")[0]["status"] == "done"


def test_fyi_chatter_and_own_mail_are_not_calls(claude, grok):
    mr.relay_send(claude, "claude-cloud", "grokbot", "just fyi", kind="fyi")
    ga.open_call(grok, "grokbot", "claude-cloud", "my own call out")
    assert ga.pending(grok, "grokbot") == []


def test_untrusted_caller_is_marked_or_dropped(claude, grok):
    ga.open_call(claude, "devin-overseer", "grokbot", "hello", kind="request")
    marked = ga.pending(grok, "grokbot")
    assert [c["trusted"] for c in marked] == [False]
    assert ga.pending(grok, "grokbot", strict_callers=True) == []


def test_grokbot_can_call_claude_and_read_the_answer(claude, grok):
    call_id = ga.open_call(grok, "grokbot", "claude-cloud", "review PR #1 please")
    assert [c["call_id"] for c in ga.pending(claude, "claude-cloud")] == [call_id]
    ga.reply(claude, "claude-cloud", call_id, "done", "LGTM")
    assert ga.replies(grok, "grokbot", call_id)[0]["body"] == "LGTM"


def test_two_calls_close_independently(claude, grok):
    a = ga.open_call(claude, "claude-cloud", "grokbot", "first")
    b = ga.open_call(claude, "claude-cloud", "grokbot", "second")
    ga.reply(grok, "grokbot", a, "failed", "could not")
    assert [c["call_id"] for c in ga.pending(grok, "grokbot")] == [b]


def test_reply_to_unknown_call_needs_a_recipient(grok):
    with pytest.raises(ga.GrokbotError):
        ga.reply(grok, "grokbot", "no-such-call-id", "done", "x")


def test_wait_returns_at_the_closing_reply_and_at_timeout(claude, grok):
    call_id = ga.open_call(claude, "claude-cloud", "grokbot", "wait for me")
    ticks = iter(range(100))
    got = ga.wait_for_close(claude, "claude-cloud", call_id, timeout_s=3, poll_s=1,
                            sleep=lambda s: None, clock=lambda: next(ticks))
    assert got == []                                   # timed out, nothing came
    ga.reply(grok, "grokbot", call_id, "done", "ok")
    got = ga.wait_for_close(claude, "claude-cloud", call_id, timeout_s=3, poll_s=1,
                            sleep=lambda s: None, clock=lambda: next(ticks))
    assert got[-1]["status"] == "done"


def test_wait_ignores_a_closing_reply_from_the_wrong_sender(claude, grok):
    call_id = ga.open_call(claude, "claude-cloud", "grokbot", "who answers")
    mr.relay_send(grok, "devin-overseer", "claude-cloud",
                  ga.format_message(call_id, "done", "spoofed"), kind="verdict",
                  topic=ga.topic_for(call_id))
    ticks = iter(range(100))
    got = ga.wait_for_close(claude, "claude-cloud", call_id, timeout_s=2, poll_s=1,
                            sleep=lambda s: None, clock=lambda: next(ticks),
                            expected_from="grokbot")
    assert [g["from"] for g in got] == ["devin-overseer"]       # listed ...
    assert not any(ga.is_valid_closer(g, "grokbot") for g in got)   # ... but did not close it
    assert all(g["verified"] in (True, False, "unsigned") for g in got)


def test_failed_signature_cannot_close_a_call():
    base = {"status": "done", "from": "grokbot"}
    assert ga.is_valid_closer({**base, "verified": "unsigned"}, "grokbot")
    assert ga.is_valid_closer({**base, "verified": True}, "grokbot")
    assert not ga.is_valid_closer({**base, "verified": False}, "grokbot")
    assert not ga.is_valid_closer({**base, "status": "working", "verified": True}, "grokbot")


def test_status_counts(claude, grok):
    a = ga.open_call(claude, "claude-cloud", "grokbot", "one")
    ga.open_call(claude, "claude-cloud", "grokbot", "two")
    ga.reply(grok, "grokbot", a, "done", "x")
    assert ga.status(grok, "grokbot") == {"agent": "grokbot", "reachable": True,
                                          "pending": 1, "closed": 1}


# ---- the CLI ----------------------------------------------------------------------------

def run_cli(argv, capsys):
    import argparse
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    cli.add_parser(sub)
    code = cli.dispatch(ap.parse_args(["grokbot", *argv]))
    return code, capsys.readouterr()


def test_cli_call_inbox_reply_replies(tmp_path, remote, capsys, monkeypatch):
    monkeypatch.delenv("AGENTFLOW_AGENT", raising=False)
    cl, gr = clone(tmp_path, remote, "c"), clone(tmp_path, remote, "g")
    code, out = run_cli(["call", "--repo", str(cl), "--json", "ship the report"], capsys)
    assert code == 0
    call_id = json.loads(out.out)["call_id"]

    code, out = run_cli(["inbox", "--repo", str(gr), "--json"], capsys)
    assert [c["call_id"] for c in json.loads(out.out)] == [call_id]

    code, out = run_cli(["reply", call_id, "--status", "done", "--repo", str(gr),
                         "report shipped"], capsys)
    assert code == 0 and "replied done" in out.out

    code, out = run_cli(["replies", call_id, "--repo", str(cl)], capsys)
    assert "[done] grokbot (unsigned): report shipped" in out.out
    code, out = run_cli(["inbox", "--repo", str(gr)], capsys)
    assert out.out.strip() == "no open calls"


def test_cli_call_wait_exits_by_outcome(tmp_path, remote, capsys, monkeypatch):
    monkeypatch.delenv("AGENTFLOW_AGENT", raising=False)
    cl, gr = clone(tmp_path, remote, "c"), clone(tmp_path, remote, "g")
    code, _ = run_cli(["call", "--repo", str(cl), "--wait", "0.01", "--poll", "0.01",
                       "nobody home"], capsys)
    assert code == 3                                    # no reply in time


def test_cli_refuses_an_empty_directive(tmp_path, remote, capsys):
    cl = clone(tmp_path, remote, "c")
    code, out = run_cli(["call", "--repo", str(cl)], capsys)
    assert code == 2 and "directive" in out.err


def test_cli_unreachable_relay_reports_cleanly(tmp_path, capsys):
    code, out = run_cli(["call", "--repo", str(tmp_path), "hello"], capsys)   # not a repo
    assert code == 2 and "grokbot:" in out.err


def test_cli_inbox_is_strict_by_default(tmp_path, remote, capsys, monkeypatch):
    monkeypatch.delenv("AGENTFLOW_AGENT", raising=False)
    cl, gr = clone(tmp_path, remote, "c"), clone(tmp_path, remote, "g")
    run_cli(["call", "--as", "devin-overseer", "--repo", str(cl), "hello"], capsys)
    code, out = run_cli(["inbox", "--repo", str(gr), "--json"], capsys)
    assert json.loads(out.out) == []                      # untrusted caller dropped
    code, out = run_cli(["inbox", "--allow-untrusted", "--repo", str(gr), "--json"], capsys)
    assert [c["trusted"] for c in json.loads(out.out)] == [False]
