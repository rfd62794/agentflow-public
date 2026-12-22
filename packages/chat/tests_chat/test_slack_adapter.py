import json
from types import SimpleNamespace

from agentflow_chat import serve
from agentflow_chat.adapters import slack, telegram
from agentflow_chat.message import Message
from agentflow_loop.messages import Action

CHANNEL = "C0CHANNEL"
OWNER = "U0OWNER"


def cfg(**extra):
    return {"token_env": "AF_TEST_SLACK", "channel_id": CHANNEL, "owner_user_id": OWNER, **extra}


def settings(tmp_path, name, adapter_cfg):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return SimpleNamespace(state_dir=tmp_path / "state", workspace=ws,
                           chat={"adapters": [name], name: adapter_cfg})


# --- slack adapter ------------------------------------------------------------------------

def test_messages_skip_bots_events_and_non_text():
    payload = {"ok": True, "messages": [
        {"type": "message", "user": "U2", "text": "later", "ts": "1758472634.000100",
         "thread_ts": "1758472634.000100"},
        {"type": "message", "subtype": "bot_message", "bot_id": "B1", "user": "UBOT",
         "text": "the bot's own reply", "ts": "1758472633.500000"},
        {"type": "message", "subtype": "channel_join", "user": "U3",
         "text": "<@U3> has joined the channel", "ts": "1758472633.400000"},
        {"type": "message", "user": OWNER, "text": "earlier", "ts": "1758472633.004200",
         "thread_ts": "1758472633.004200"},
    ]}
    got = slack.messages(cfg(), payload)
    assert [m.text for _, m in got] == ["earlier", "later"]     # oldest first
    assert got[0] == ("1758472633.004200",
                      Message("slack", CHANNEL, OWNER, "earlier", thread="1758472633.004200"))


def test_only_the_owner_in_the_channel_is_allowed():
    c = cfg()
    assert slack.allowed(c, Message("slack", CHANNEL, OWNER, "x"))
    assert not slack.allowed(c, Message("slack", "C0OTHER", OWNER, "x"))
    assert not slack.allowed(c, Message("slack", CHANNEL, "U0OTHER", "x"))


def test_poll_fetches_strictly_after_the_offset(monkeypatch):
    monkeypatch.setenv("AF_TEST_SLACK", "tok")
    monkeypatch.setattr(slack, "POLL_INTERVAL", 0)
    calls = []

    def call(tok, method, params, timeout):
        calls.append((tok, method, params))
        return {"ok": True, "messages": [
            {"type": "message", "user": OWNER, "text": "two", "ts": "1758472634.000001",
             "thread_ts": "1758472634.000001"},
            {"type": "message", "user": OWNER, "text": "one", "ts": "1758472633.004200",
             "thread_ts": "1758472633.004200"},
        ]}

    msgs, offset = slack.poll(cfg(), "1758472633.004100", call=call, timeout=1)
    assert calls == [("tok", "conversations.history",
                      {"channel": CHANNEL, "limit": slack.HISTORY_LIMIT,
                       "oldest": "1758472633.004100"})]
    assert [m.text for m in msgs] == ["one", "two"]
    assert offset == "1758472634.000001"


def test_poll_drops_the_boundary_message_and_keeps_the_offset(monkeypatch):
    monkeypatch.setenv("AF_TEST_SLACK", "tok")
    monkeypatch.setattr(slack, "POLL_INTERVAL", 0)
    boundary = "1758472633.004200"

    def call(*a):
        return {"ok": True, "messages": [
            {"type": "message", "user": OWNER, "text": "same ts", "ts": boundary}]}

    msgs, offset = slack.poll(cfg(), boundary, call=call, timeout=1)
    assert msgs == [] and offset == boundary


def test_poll_and_send_report_transport_failures(monkeypatch):
    monkeypatch.setenv("AF_TEST_SLACK", "tok")
    monkeypatch.setattr(slack, "POLL_INTERVAL", 0)
    assert slack.poll(cfg(), "1.0", call=lambda *a: None, timeout=1) is None
    assert slack.send(cfg(), CHANNEL, "hi", call=lambda *a: None) is False
    assert slack.poll({"token_env": "NOPE_NOT_SET"}, "1.0", call=lambda *a: None) is None


def test_send_posts_into_the_thread(monkeypatch):
    monkeypatch.setenv("AF_TEST_SLACK", "tok")
    calls = []

    def call(tok, method, params, timeout):
        calls.append((method, params))
        return {"ok": True, "ts": "1758472635.000000"}

    assert slack.send(cfg(), CHANNEL, "answer", "1758472633.004200", call=call)
    assert calls[-1] == ("chat.postMessage",
                         {"channel": CHANNEL, "text": "answer", "thread_ts": "1758472633.004200"})
    assert slack.send(cfg(), CHANNEL, "root", call=call)
    assert calls[-1] == ("chat.postMessage", {"channel": CHANNEL, "text": "root"})


def test_send_names_the_responder(monkeypatch):
    monkeypatch.setenv("AF_TEST_SLACK", "tok")
    calls = []

    def call(tok, method, params, timeout):
        calls.append(params)
        return {"ok": True, "ts": "1"}

    assert slack.send(cfg(), CHANNEL, "on it", who="devin", call=call)
    assert calls[-1]["text"] == "**devin** — on it"
    assert slack.send(cfg(), CHANNEL, "plain", call=call)      # no who: today's look
    assert calls[-1]["text"] == "plain"


def test_send_renders_block_kit_actions(monkeypatch):
    monkeypatch.setenv("AF_TEST_SLACK", "tok")
    calls = []
    actions = (Action("retry", "retry 1", 1), Action("why", "? 1", 1))

    def call(tok, method, params, timeout):
        calls.append((method, params))
        return {"ok": True, "ts": "1"}

    assert slack.send(cfg(), CHANNEL, "digest", actions=actions, call=call)
    assert calls[-1][1]["blocks"] == [{"type": "actions", "elements": [
        {"type": "button", "text": {"type": "plain_text", "text": "retry 1"},
         "action_id": "agentflow_retry_1", "value": "retry:1"},
        {"type": "button", "text": {"type": "plain_text", "text": "? 1"},
         "action_id": "agentflow_why_1", "value": "why:1"}]}]
    assert slack.send(cfg(), CHANNEL, "fyi", actions=(), call=call)
    assert "blocks" not in calls[-1][1]


def interactive_frame(value="retry:3"):
    return {"type": "interactive", "envelope_id": "env-1", "payload": {
        "type": "block_actions", "user": {"id": OWNER}, "channel": {"id": CHANNEL},
        "message": {"ts": "10.1", "text": "digest"}, "actions": [{"value": value}]}}


class FakeSocket:
    def __init__(self, frame):
        self.frame = frame
        self.sent = []

    def recv(self, timeout):
        return json.dumps(self.frame)

    def send(self, value):
        self.sent.append(json.loads(value))


def test_socket_mode_acks_and_desugars_interaction(monkeypatch):
    monkeypatch.setenv("AF_TEST_SLACK_APP", "xapp-test")
    c = cfg(app_token_env="AF_TEST_SLACK_APP")
    ws = FakeSocket(interactive_frame())
    slack._SOCKET_CONNECTIONS.clear()
    got = slack.receive(c, call=lambda *a: {"ok": True, "url": "wss://example.invalid"},
                        connect=lambda url: ws)
    assert ws.sent == [{"envelope_id": "env-1"}]
    assert got == [Message("slack", CHANNEL, OWNER, "retry 3", callback={
        "id": "env-1", "data": "retry:3", "message_ts": "10.1", "text": "digest",
        "channel": CHANNEL, "user": OWNER})]


def callback_message(value):
    return Message("slack", CHANNEL, OWNER, slack._desugar(value) or value, callback={
        "id": "env-1", "data": value, "message_ts": "10.1", "text": "digest",
        "channel": CHANNEL, "user": OWNER})


def test_drop_requires_a_confirm_tap(monkeypatch):
    monkeypatch.setenv("AF_TEST_SLACK", "tok")
    calls = []
    routed = []
    out = slack.tap(cfg(), callback_message("drop:3"), lambda: routed.append(True),
                    call=lambda tok, method, params, timeout: calls.append((method, params)))
    assert out == "drop 3: asked to confirm" and routed == []
    assert calls[0][1]["blocks"][0]["elements"][0]["value"] == "drop!:3"


def test_confirmed_tap_routes_like_typed_reply(monkeypatch):
    monkeypatch.setenv("AF_TEST_SLACK", "tok")
    calls = []
    msg = callback_message("drop!:3")
    assert msg.text == "drop 3"
    out = slack.tap(cfg(), msg, lambda: "3: dropped",
                    call=lambda tok, method, params, timeout: calls.append((method, params)))
    assert out == "3: dropped"
    assert calls == [("chat.update", {"channel": CHANNEL, "ts": "10.1",
                                      "text": "digest\n✓ 3: dropped", "blocks": []})]


class Svc:
    def __init__(self, outcome):
        self.outcome = outcome
        self.seen = []

    def queue_reply(self, text, msg):
        self.seen.append(text)
        return self.outcome


def test_handle_one_routes_interaction_through_queue_reply(tmp_path, monkeypatch):
    monkeypatch.setenv("AF_TEST_SLACK", "tok")
    svc = Svc("3: running again")
    calls = []
    out = serve.handle_one(SimpleNamespace(state_dir=tmp_path / "state"), cfg(), "slack",
                           callback_message("retry:3"), services=svc,
                           call=lambda tok, method, params, timeout: calls.append((method, params)))
    assert out == "3: running again" and svc.seen == ["retry 3"]
    assert calls[0][0] == "chat.update"


def test_stale_tap_posts_honest_refusal(monkeypatch):
    monkeypatch.setenv("AF_TEST_SLACK", "tok")
    calls = []
    refusal = "3 is no longer pending (Review)"
    slack.tap(cfg(), callback_message("retry:3"), lambda: refusal,
              call=lambda tok, method, params, timeout: calls.append((method, params)))
    assert calls[0][1]["text"] == f"digest\n✗ {refusal}"
    assert calls[0][1]["blocks"] == []


def test_token_can_come_from_a_secrets_file(tmp_path, monkeypatch):
    monkeypatch.delenv("AF_TEST_SLACK", raising=False)
    secrets = tmp_path / "slack.env"
    secrets.write_text("OTHER=x\nSLACK_BOT_TOKEN=xoxb-abc\n", encoding="utf-8")
    c = cfg(token_file=str(secrets), token_key="SLACK_BOT_TOKEN")
    assert slack.token(c) == "xoxb-abc"


# --- serve wiring ---------------------------------------------------------------------------

def test_serve_registers_the_slack_adapter():
    assert serve.adapter("slack") is slack


def test_serve_keeps_slacks_offset_a_string(tmp_path, monkeypatch):
    s = settings(tmp_path, "slack", cfg())
    s.state_dir.mkdir(parents=True)
    (s.state_dir / "chat-offsets.json").write_text(
        json.dumps({"slack": "1758472633.004200"}), encoding="utf-8")
    seen = {}

    def fake_poll(c, offset, *, timeout):
        seen["offset"] = offset
        return [], "1758472635.000000"

    monkeypatch.setattr(slack, "poll", fake_poll)
    assert serve.serve(s, once=True) == 0
    assert seen["offset"] == "1758472633.004200"
    saved = json.loads((s.state_dir / "chat-offsets.json").read_text(encoding="utf-8"))
    assert saved == {"slack": "1758472635.000000"}


def test_serve_still_hands_telegram_an_int(tmp_path, monkeypatch):
    s = settings(tmp_path, "telegram", {"token_env": "AF_TEST_TG", "owner_chat_id": "1"})
    s.state_dir.mkdir(parents=True)
    (s.state_dir / "chat-offsets.json").write_text(json.dumps({"telegram": 41}), encoding="utf-8")
    seen = {}

    def fake_poll(c, offset, *, timeout):
        seen["offset"] = offset
        return [], 42

    monkeypatch.setattr(telegram, "poll", fake_poll)
    assert serve.serve(s, once=True) == 0
    assert seen["offset"] == 41


def test_a_missing_offset_still_defaults_to_zero(tmp_path, monkeypatch):
    s = settings(tmp_path, "slack", cfg())
    seen = {}

    def fake_poll(c, offset, *, timeout):
        seen["offset"] = offset
        return [], "1758472633.004200"

    monkeypatch.setattr(slack, "poll", fake_poll)
    assert serve.serve(s, once=True) == 0
    assert seen["offset"] == 0
