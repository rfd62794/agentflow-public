"""Swarm message formats (docs/MAIL_FORMATS.md): compose() writes a block that always
routes, lint() notes departures without refusing anything, and `mailbox send --type`
composes the block and takes the type's own kind."""

import types

import pytest

from agentflow_loop import mail_block, mail_route
from agentflow_loop.mailbox import MailboxError
from agentflow_loop.mailbox_cli import _typed

ACTORS = {"devin-tower", "devin-tower-overseer"}


def rec(text, kind):
    return {"from": "devin-tower", "to": "devin-tower-overseer", "kind": kind,
            "mid": "mm-f", "at": "2026-12-06T00:00:00+00:00", "text": text}


def test_compose_routes_on_the_types_own_kind():
    text = mail_block.compose("verify_request",
                              {"repo": "AgentFlow", "ref": "#1293", "sha": "4b28dc05",
                               "tier": "fast"}, "docs only")
    assert text.startswith("```agentflow/1\ntype: verify_request\n")
    assert text.endswith("```\ndocs only")
    kind = mail_block.REGISTRY["verify_request"].kind
    assert mail_route.route(rec(text, kind), ACTORS) == ("evidence", "ok")


def test_every_new_type_composes_and_routes():
    bodies = {"status": {"state": "idle"},
              "handback": {"repo": "R", "ref": "#1", "sha": "abc12345"},
              "verify_request": {"repo": "R", "ref": "#1", "sha": "abc12345"},
              "decision": {"repo": "R", "ref": "#1", "choice": "keep it"},
              "assign": {"repo": "R", "ref": "#1", "ask": "rework per #861762"},
              "answer": {"re": "#8692", "a": "yes"}}
    for type_, fields in bodies.items():
        text = mail_block.compose(type_, fields)
        spec = mail_block.REGISTRY[type_]
        assert mail_route.route(rec(text, spec.kind), ACTORS) == (
            mail_block.HANDLERS[type_], "ok"), type_
        assert type_ in mail_block.BODY_CAP


def test_compose_refuses_what_would_not_route():
    with pytest.raises(ValueError, match="needs sha"):
        mail_block.compose("verify_request", {"repo": "R", "ref": "#1"})
    with pytest.raises(ValueError, match="needs one of pr, sha"):
        mail_block.compose("handback", {"repo": "R", "ref": "#1"})
    with pytest.raises(ValueError, match="one line"):
        mail_block.compose("status", {"state": "a\nb"})
    with pytest.raises(ValueError, match="unknown type"):
        mail_block.compose("teleport", {})
    with pytest.raises(ValueError, match="bad field"):
        mail_block.compose("status", {"state": "x", "bad key": "y"})


def test_compose_drops_empty_optional_fields():
    text = mail_block.compose("status", {"state": "working", "delta": ""})
    assert "delta" not in text


def test_lint_is_quiet_on_a_clean_typed_message_and_ignores_the_stamp():
    text = mail_block.compose("claim", {"repo": "R", "ref": "#7"}, "taking review")
    assert mail_block.lint(text + "\n[session claude-code 1 pid 2 started 3 code 4]",
                           "devin-tower") == []


def test_lint_notes_untyped_long_and_self_named_mail():
    notes = mail_block.lint("devin-tower (tower): " + "x" * 900, "devin-tower")
    assert any("no agentflow/1 block" in n and "untyped cap" in n for n in notes)
    assert any("sender's own name" in n for n in notes)
    assert mail_block.lint("short note") == ["no agentflow/1 block; type it with --type"]


def test_lint_notes_a_body_over_its_type_cap_and_a_bad_block():
    long_body = mail_block.compose("status", {"state": "working"}, "y" * 400)
    assert any("status body is 400 chars (cap 300)" in n
               for n in mail_block.lint(long_body))
    bad = "```agentflow/1\ntype: claim\nrepo: R\n```"
    assert any("would not route (invalid)" in n for n in mail_block.lint(bad))


def args(**kw):
    base = {"kind": "", "mail_type": "", "fields": []}
    base.update(kw)
    return types.SimpleNamespace(**base)


def test_send_type_composes_the_block_and_takes_its_kind(capsys):
    text, kind = _typed(args(mail_type="verify_result",
                             fields=["repo=AgentFlow", "ref=#1293", "sha=4b28dc05",
                                     "safe=true", "tier=docs"]), "", "claude-duet-overseer")
    assert kind == "verdict"
    assert "safe: true" in text and "tier: docs" in text
    assert capsys.readouterr().err == ""          # a clean typed message: no notes


def test_send_untyped_still_sends_but_notes_it(capsys):
    text, kind = _typed(args(kind="fyi"), "plain words", "x")
    assert (text, kind) == ("plain words", "fyi")
    assert "format: no agentflow/1 block" in capsys.readouterr().err


def test_send_type_refusals():
    with pytest.raises(MailboxError, match="needs --type"):
        _typed(args(fields=["a=b"]), "t", "x")
    with pytest.raises(MailboxError, match="KEY=VALUE"):
        _typed(args(mail_type="status", fields=["state"]), "", "x")
    with pytest.raises(MailboxError, match="given twice"):
        _typed(args(mail_type="status", fields=["state=a", "state=b"]), "", "x")
    with pytest.raises(MailboxError, match="is kind request, not fyi"):
        _typed(args(mail_type="verify_request", kind="fyi",
                    fields=["repo=R", "ref=#1", "sha=abc"]), "", "x")
    with pytest.raises(MailboxError, match="needs sha"):
        _typed(args(mail_type="verify_request", fields=["repo=R", "ref=#1"]), "", "x")


def test_parser_accepts_type_and_fields_on_send_and_relay_send():
    import argparse

    from agentflow_loop.cli_commands import mailbox as mailbox_cmd
    ap = argparse.ArgumentParser(prog="agentflow")
    mailbox_cmd.add_parser(ap.add_subparsers(dest="cmd", required=True))
    a = ap.parse_args(["mailbox", "send", "--to", "x", "--type", "status",
                       "-f", "state=idle", "-f", "delta=none"])
    assert a.mail_type == "status" and a.fields == ["state=idle", "delta=none"]
    assert a.text is None
    a = ap.parse_args(["mailbox", "relay", "send", "--to", "x", "--type", "claim",
                       "-f", "repo=R", "-f", "ref=#1"])
    assert a.mail_type == "claim" and a.relay_cmd == "send"


def test_audit_counts_typed_superseded_and_stamp_without_text():
    from datetime import datetime, timezone

    from agentflow_loop import mail_audit
    now = datetime(2026, 12, 6, tzinfo=timezone.utc)
    typed = mail_block.compose("status", {"state": "idle"})
    recs = [
        {"mid": "a", "at": "2026-12-05T00:00:00+00:00", "from": "x", "to": "y",
         "topic": "beat", "text": "old beat\n[session s]"},
        {"mid": "b", "at": "2026-12-05T01:00:00+00:00", "from": "x", "to": "y",
         "topic": "beat", "text": typed},
        {"mid": "b", "at": "2026-12-05T01:00:00+00:00", "from": "x", "to": "y",
         "topic": "beat", "text": typed},                       # same mid twice
        {"mid": "c", "at": "2026-11-01T00:00:00+00:00", "from": "x", "to": "y",
         "text": "too old"},
    ]
    out = mail_audit.audit(mail_audit.dedupe(recs), days=7, now=now)
    assert out["messages"] == 2 and out["typed"] == 1 and out["lint_clean"] == 1
    assert out["superseded_same_topic"] == 1 and out["superseded_chars"] == len("old beat\n[session s]")
    assert out["session_stamp_chars"] == len("\n[session s]")
    assert "text" not in json_dump(out)


def json_dump(obj):
    import json
    return json.dumps(obj)


def test_lint_accepts_the_verify_lanes_json_verdict():
    assert mail_block.lint('{"evidence_ref": "agentflow__4b28dc05aa11", "safe": true}') == []
    assert mail_block.lint('{"other": 1}') != []


def test_lint_notes_a_block_stuffed_with_prose():
    fields = {f"k{i}": "w" * 100 for i in range(8)}
    text = mail_block.compose("status", {"state": "working", **fields})
    assert any("soft cap 600" in n for n in mail_block.lint(text))


def test_answer_surfaces_and_is_never_folded():
    from agentflow_loop import mail_fold
    text = mail_block.compose("answer", {"re": "#8692", "a": "yes, merged"})
    kind = mail_block.REGISTRY["answer"].kind
    assert kind not in mail_fold.FOLDABLE
    assert mail_route.route(rec(text, kind), ACTORS) == ("surface", "ok")


def test_compose_refuses_a_body_holding_its_own_block():
    inner = mail_block.compose("claim", {"repo": "R", "ref": "#1"})
    with pytest.raises(ValueError, match="its own agentflow block"):
        mail_block.compose("status", {"state": "idle"}, "quoting:\n" + inner)


def test_compose_error_names_the_real_problem():
    with pytest.raises(ValueError, match="safe must be true or false"):
        mail_block.compose("verify_result", {"repo": "R", "ref": "#1", "sha": "abc",
                                             "safe": "maybe"})
    with pytest.raises(ValueError) as exc:
        mail_block.compose("handback", {"repo": "R", "ref": "#1", "pr": "2",
                                        "left": "z" * 400})
    assert "oversize" in str(exc.value) and "needs one of" not in str(exc.value)


def test_sender_name_check_matches_the_whole_name_only():
    assert any("sender's own name" in n for n in mail_block.lint("Nova: done", "nova"))
    assert not any("sender's own name" in n
                   for n in mail_block.lint("devin-tower-overseer said ok", "devin-tower"))
    assert not any("sender's own name" in n
                   for n in mail_block.lint("Nova-style rollout", "nova"))


def test_lint_never_raises(monkeypatch):
    monkeypatch.setattr(mail_block, "_lint", lambda *a: 1 / 0)
    assert mail_block.lint("anything", "x") == []


def test_audit_keeps_the_copy_with_a_sender_and_counts_machine_verdicts():
    from agentflow_loop import mail_audit
    recs = [{"mid": "m", "at": "2026-12-05T00:00:00+00:00", "from": "x", "text": "t"},
            {"mid": "m", "at": "2026-12-05T00:00:00+00:00", "text": "t"}]
    assert mail_audit.dedupe(recs)[0]["from"] == "x"
    from datetime import datetime, timezone
    out = mail_audit.audit([{"mid": "v", "at": "2026-12-05T00:00:00+00:00",
                             "text": '{"evidence_ref": "agentflow__abc"}'}], 7,
                           datetime(2026, 12, 6, tzinfo=timezone.utc))
    assert out["machine_verdicts"] == 1 and out["typed"] == 0


def test_hand_written_block_without_type_takes_its_kind_and_mismatch_is_noted(capsys):
    text = mail_block.compose("handback", {"repo": "R", "ref": "#1", "pr": "2"})
    assert _typed(args(), text, "x") == (text, "handoff")
    assert capsys.readouterr().err == ""
    _typed(args(kind="fyi"), text, "x")
    assert "is kind handoff; it will not route" in capsys.readouterr().err


def test_question_over_200_chars_says_so():
    with pytest.raises(ValueError, match="q is over 200 chars"):
        mail_block.compose("question", {"repo": "R", "ref": "#1", "q": "q" * 201})


def test_typed_request_send_starts_the_reply_timer(monkeypatch, tmp_path):
    """mailbox send --type question ends in a fence, not '?': kind request still asks."""
    from agentflow_loop import mailbox_cli
    from agentflow_loop import mailbox_relay as mr
    started = []
    monkeypatch.setattr(mailbox_cli, "_timed", lambda fn: started.append(fn))
    monkeypatch.setattr(mailbox_cli, "_stamped", lambda a, agent, block, text: text)
    monkeypatch.setattr(mailbox_cli, "resolve", lambda a: (
        types.SimpleNamespace(agent="x", problems=[]), {}))
    monkeypatch.setattr(mr, "aliased", lambda *a, **k: "")
    monkeypatch.setattr(mr, "relay_agents", lambda block: {})
    monkeypatch.setattr(mr, "send_any", lambda *a, **k: ("hub", 1, ""))
    a = types.SimpleNamespace(mailbox_cmd="send", to="y", text=None, text_file=None,
                              kind="", topic="t", mail_type="question",
                              fields=["repo=R", "ref=#1", "q=merge it today"],
                              refuse_2nd_session=False)
    assert mailbox_cli.main(a) == 0
    assert len(started) == 1
