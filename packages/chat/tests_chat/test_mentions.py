"""Room mentions: a say post that names an agent becomes queue work or a mailbox
message - never a reply into the room."""
import json
from types import SimpleNamespace

from agentflow_chat import mentions, serve


def _settings(tmp_path):
    return SimpleNamespace(state_dir=tmp_path / "state", workspace=tmp_path / "ws",
                           protected=frozenset())


def _room(tmp_path):
    path = tmp_path / "state" / "web-chat.jsonl"
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]


class Svc:
    def __init__(self, refusal=None):
        self.devin_calls = []
        self.gated = []
        self.refusal = refusal

    def power_gate(self, kind):
        self.gated.append(kind)
        return self.refusal

    def devin(self, task, msg):
        self.devin_calls.append((task, msg.channel, msg.user))
        return f"Devin is on it: {task}"


def _mails():
    sent = []

    def send_mail(settings, sender, to, text):
        sent.append((sender, to, text))
        return f"mailed @{to} via hub (#1)"

    return sent, send_mail


# --- @devin: queue work ---------------------------------------------------------------

def test_a_devin_mention_dispatches_like_the_chat_contract(tmp_path):
    svc = Svc()
    out = mentions.scan(_settings(tmp_path), "robert", "@devin AgentFlow: fix the tests",
                        actor="robert-claude", services=svc)
    assert out == "Devin is on it: AgentFlow: fix the tests"
    assert svc.devin_calls == [("AgentFlow: fix the tests", "room", "robert")]
    assert svc.gated == ["devin"]


def test_a_devin_mention_allows_the_colon_after_the_name(tmp_path):
    svc = Svc()
    mentions.scan(_settings(tmp_path), "robert", "@devin: AgentFlow: fix it",
                  actor="robert-claude", services=svc)
    assert svc.devin_calls == [("AgentFlow: fix it", "room", "robert")]


def test_the_devin_dispatch_line_typed_into_the_room_still_dispatches(tmp_path):
    """`devin: <repo>: <task>` in the say box is the gap this exists for - it becomes
    the same queue work as in chat; the router contract itself is untouched."""
    svc = Svc()
    mentions.scan(_settings(tmp_path), "robert", "devin: AgentFlow: fix it",
                  actor="robert-claude", services=svc)
    assert svc.devin_calls == [("AgentFlow: fix it", "room", "robert")]


def test_a_devin_mention_with_no_repo_shape_reports_the_usage_error(tmp_path):
    svc = Svc()
    svc.devin = lambda task, msg: "Devin task not started: use: devin: <repo>: <task>"
    out = mentions.scan(_settings(tmp_path), "robert", "@devin look at X",
                        actor="robert-claude", services=svc)
    assert out == "Devin task not started: use: devin: <repo>: <task>"


# --- @<agent>: mailbox notification ----------------------------------------------------

def test_another_agents_mention_becomes_mail(tmp_path):
    sent, send_mail = _mails()
    out = mentions.scan(_settings(tmp_path), "robert", "@claude-laptop check PR 5",
                        actor="robert-claude", services=Svc(), send_mail=send_mail)
    assert out == "mailed @claude-laptop via hub (#1)"
    assert sent == [("robert", "claude-laptop", "check PR 5")]


def test_names_fold_to_the_mailbox_shape(tmp_path):
    sent, send_mail = _mails()
    mentions.scan(_settings(tmp_path), "Robert Devin", "@Tobor_Laptop ping",
                  actor="robert-claude", services=Svc(), send_mail=send_mail)
    assert sent == [("robert-devin", "tobor-laptop", "ping")]


def test_a_post_mentioning_its_own_sender_is_just_a_statement(tmp_path):
    """An agent's status line that starts with its own name must not order itself."""
    sent, send_mail = _mails()
    svc = Svc()
    assert mentions.scan(_settings(tmp_path), "devin", "@devin AgentFlow: still running",
                         actor="devin", services=svc, send_mail=send_mail) == ""
    assert mentions.scan(_settings(tmp_path), "devin", "devin: AgentFlow: still running",
                         actor="devin", services=svc, send_mail=send_mail) == ""
    assert svc.devin_calls == [] and sent == []


# --- not a mention ---------------------------------------------------------------------

def test_plain_posts_and_a_bare_at_name_scan_to_nothing(tmp_path):
    sent, send_mail = _mails()
    svc = Svc()
    s = _settings(tmp_path)
    for text in ("all quiet", "devin done for today", "@devin", "email me @ claude", ""):
        assert mentions.scan(s, "robert", text, actor="robert-claude", services=svc,
                             send_mail=send_mail) == ""
    assert svc.devin_calls == [] and sent == []


def test_an_undeliverable_mention_is_a_line_not_a_failure(tmp_path):
    def dead_mail(*a, **k):
        raise ValueError("no hub configured; and [mailbox] relay is off")

    out = mentions.scan(_settings(tmp_path), "robert", "@tobor-laptop ping",
                        actor="robert-claude", services=Svc(), send_mail=dead_mail)
    assert out == "mention not delivered: no hub configured; and [mailbox] relay is off"


# --- the power gate ---------------------------------------------------------------------

def test_a_refused_power_mode_holds_the_mentions_effect(tmp_path):
    sent, send_mail = _mails()
    svc = Svc(refusal="install is in low power mode")
    s = _settings(tmp_path)
    out = mentions.scan(s, "robert", "@devin AgentFlow: fix", actor="robert-claude",
                        services=svc, send_mail=send_mail)
    assert out == "@devin not dispatched: install is in low power mode"
    out = mentions.scan(s, "robert", "@claude-laptop hi", actor="robert-claude",
                      services=svc, send_mail=send_mail)
    assert out == "@claude-laptop not notified: install is in low power mode"
    assert svc.devin_calls == [] and sent == []


# --- say() still appends first ----------------------------------------------------------

def test_say_appends_the_post_then_scans_and_reports(tmp_path):
    sent, send_mail = _mails()
    svc = Svc()
    s = _settings(tmp_path)
    out = serve.say(s, "robert", "@devin AgentFlow: fix it", services=svc,
                    send_mail=send_mail)
    assert out == "posted as robert - Devin is on it: AgentFlow: fix it"
    assert [(m["who"], m["text"]) for m in _room(tmp_path)] == [
        ("robert", "@devin AgentFlow: fix it")]          # exactly one line: the post
    assert "say robert: Devin is on it" in (s.state_dir / "chat.log").read_text(
        encoding="utf-8")


def test_say_with_a_mention_never_writes_a_reply_into_the_room(tmp_path, monkeypatch):
    """The room rule, end to end: a say is append-only and the scan adds no post -
    and the router still never runs (monkeypatched to explode)."""
    monkeypatch.setattr(serve.router, "handle",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("router touched")))
    sent, send_mail = _mails()
    s = _settings(tmp_path)
    serve.say(s, "robert", "@claude-laptop check the queue", services=Svc(),
              send_mail=send_mail)
    assert sent == [("robert", "claude-laptop", "check the queue")]
    assert len(_room(tmp_path)) == 1
    assert _room(tmp_path)[0]["who"] == "robert"


def test_say_a_mail_that_cannot_send_still_posts(tmp_path):
    def dead_mail(*a, **k):
        raise ValueError("no hub")

    s = _settings(tmp_path)
    out = serve.say(s, "robert", "@claude-laptop hi", services=Svc(), send_mail=dead_mail)
    assert out.startswith("posted as robert - mention not delivered")
    assert len(_room(tmp_path)) == 1
