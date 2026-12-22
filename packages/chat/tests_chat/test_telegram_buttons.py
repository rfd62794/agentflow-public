"""Telegram inline buttons: a callback_query tap becomes a synthetic Message whose text
is the reply Robert would have typed, routed through the same apply_reply. The ack
toasts the outcome, the keyboard is edited in place so nothing double-fires, and the
terminal `drop` is two-tap. All network goes through the `_call` seam - nothing real.
"""

import json
from types import SimpleNamespace

import pytest

from agentflow_chat import serve
from agentflow_chat.adapters import telegram
from agentflow_chat.message import Message
from agentflow_loop.messages import Action

OWNER = "42"
CFG = {"token_env": "AF_TEST_TG", "owner_chat_id": OWNER}


def fake_call(calls, results=None):
    results = results or {}

    def call(tok, method, params, timeout):
        calls.append((method, params))
        return results.get(method, {"ok": True})
    return call


def tap_msg(data: str, *, text="digest text", message_id=77) -> Message:
    cb = {"id": "cbq1", "message_id": message_id, "data": data, "text": text}
    return Message("telegram", OWNER, "9", telegram._desugar(data) or data, callback=cb)


def actions(*ns):
    return tuple(Action(v, f"{v} {n}" if v != "why" else f"? {n}", n)
                 for n in ns for v in ("retry", "drop", "why"))


# --- the poll gains callback_query -------------------------------------------------

def test_poll_asks_for_callback_query_updates(monkeypatch):
    monkeypatch.setenv("AF_TEST_TG", "tok")
    calls = []
    telegram.poll(CFG, 40, call=fake_call(calls, {"getUpdates": {"ok": True, "result": []}}),
                  timeout=1)
    assert json.loads(calls[0][1]["allowed_updates"]) == ["message", "callback_query"]


def test_a_callback_query_becomes_the_typed_reply():
    payload = {"ok": True, "result": [{"update_id": 9, "callback_query": {
        "id": "cbq1", "from": {"id": 9}, "data": "retry:3",
        "message": {"message_id": 77, "chat": {"id": 42}, "text": "digest"}}}]}
    [(uid, msg)] = telegram.messages(payload)
    assert uid == 9 and msg.text == "retry 3"
    assert msg.callback == {"id": "cbq1", "message_id": 77, "data": "retry:3",
                            "text": "digest"}


def test_an_unusable_callback_still_advances_the_offset(monkeypatch):
    """A callback_query with no message (an inline-message tap) cannot become a
    Message - but its update_id must still be confirmed or the poll re-sees it."""
    monkeypatch.setenv("AF_TEST_TG", "tok")
    payload = {"ok": True, "result": [{"update_id": 9, "callback_query": {
        "id": "c", "from": {"id": 9}, "data": "retry:3", "inline_message_id": "x"}}]}
    msgs, offset = telegram.poll(CFG, 5, call=fake_call([], {"getUpdates": payload}),
                                 timeout=1)
    assert msgs == [] and offset == 10


def test_updates_mix_plain_messages_and_taps():
    payload = {"ok": True, "result": [
        {"update_id": 9, "message": {"text": "status", "chat": {"id": 42}}},
        {"update_id": 10, "callback_query": {"id": "c", "from": {"id": 9},
                                           "data": "why:2",
                                           "message": {"message_id": 5, "chat": {"id": 42}}}},
    ]}
    got = telegram.messages(payload)
    assert [(u, m.text) for u, m in got] == [(9, "status"), (10, "why 2")]
    assert got[0][1].callback is None and got[1][1].callback is not None


# --- the keyboard ------------------------------------------------------------------

def test_send_renders_one_row_per_action_item(monkeypatch):
    monkeypatch.setenv("AF_TEST_TG", "tok")
    calls = []
    ok = telegram.send(CFG, OWNER, "digest", actions=actions(1, 2),
                       call=fake_call(calls, {"sendMessage": {"ok": True,
                                                              "result": {"message_id": 77}}}))
    assert ok
    markup = json.loads(calls[0][1]["reply_markup"])
    assert markup == {"inline_keyboard": [
        [{"text": "retry 1", "callback_data": "retry:1"},
         {"text": "drop 1", "callback_data": "drop:1"},
         {"text": "? 1", "callback_data": "why:1"}],
        [{"text": "retry 2", "callback_data": "retry:2"},
         {"text": "drop 2", "callback_data": "drop:2"},
         {"text": "? 2", "callback_data": "why:2"}]]}
    # the keyboard is remembered under the sent message id, for a later Cancel
    assert telegram._KEYBOARDS[("42", 77)] == markup


def test_send_without_actions_sends_no_markup(monkeypatch):
    monkeypatch.setenv("AF_TEST_TG", "tok")
    calls = []
    telegram.send(CFG, OWNER, "plain", call=fake_call(calls))
    assert "reply_markup" not in calls[0][1]


def test_every_payload_stays_under_telegrams_64_byte_cap():
    for n in (1, 99, 999):                       # decisions.number() assigns 1..999
        for verb in ("retry", "drop", "why", "drop!", "cancel"):
            assert len(f"{verb}:{n}".encode()) <= 64


# --- the tap -----------------------------------------------------------------------

def test_a_tap_toasts_the_outcome_then_edits_in_place(monkeypatch):
    monkeypatch.setenv("AF_TEST_TG", "tok")
    calls, routed = [], []
    out = telegram.tap(CFG, tap_msg("retry:3"),
                       lambda: routed.append(1) or "3: running again",
                       call=fake_call(calls))
    assert out == "3: running again" and routed == [1]
    methods = [m for m, _ in calls]
    # the ack leads the edit work - the toast carries the real outcome line
    assert methods == ["answerCallbackQuery", "editMessageReplyMarkup", "editMessageText"]
    assert calls[0][1] == {"callback_query_id": "cbq1", "text": "3: running again"}
    assert json.loads(calls[1][1]["reply_markup"]) == {"inline_keyboard": []}
    assert calls[2][1]["text"] == "digest text\n✓ 3: running again"


def test_a_stale_tap_gets_the_honest_refusal(monkeypatch):
    """The reply re-checks live state (it is apply_reply), so a tap on an item that
    moved on toasts the refusal line, not an error."""
    monkeypatch.setenv("AF_TEST_TG", "tok")
    calls = []
    refusal = "3: in Review - merge the branch first, then mark it Done"
    telegram.tap(CFG, tap_msg("retry:3"), lambda: refusal, call=fake_call(calls))
    assert calls[0] == ("answerCallbackQuery",
                        {"callback_query_id": "cbq1", "text": refusal})
    assert calls[2][1]["text"].endswith(f"✗ {refusal}")


def test_drop_is_two_tap_and_the_first_tap_never_acts(monkeypatch):
    monkeypatch.setenv("AF_TEST_TG", "tok")
    calls = []

    def route():
        raise AssertionError("the first drop tap must not reach the router")

    out = telegram.tap(CFG, tap_msg("drop:3"), route, call=fake_call(calls))
    assert out == "drop 3: asked to confirm"
    methods = [m for m, _ in calls]
    assert methods == ["answerCallbackQuery", "editMessageReplyMarkup"]
    assert json.loads(calls[1][1]["reply_markup"]) == {"inline_keyboard": [[
        {"text": "Confirm drop 3", "callback_data": "drop!:3"},
        {"text": "Cancel", "callback_data": "cancel:3"}]]}


def test_the_confirmed_drop_routes_like_a_typed_drop(monkeypatch):
    monkeypatch.setenv("AF_TEST_TG", "tok")
    calls, seen = [], []
    msg = tap_msg("drop!:3")
    assert msg.text == "drop 3"
    telegram.tap(CFG, msg, lambda: seen.append(msg.text) or "3: dropped",
                 call=fake_call(calls))
    assert seen == ["drop 3"]
    assert calls[2][1]["text"] == "digest text\n✓ 3: dropped"


def test_cancel_puts_the_keyboard_back(monkeypatch):
    monkeypatch.setenv("AF_TEST_TG", "tok")
    calls = []
    markup = telegram.keyboard(actions(1, 2))
    telegram._KEYBOARDS[("42", 77)] = markup
    out = telegram.tap(CFG, tap_msg("cancel:3"), lambda: "unreached",
                       call=fake_call(calls))
    assert out == "cancelled"
    assert json.loads(calls[1][1]["reply_markup"]) == markup
    assert ("42", 77) not in telegram._KEYBOARDS


def test_an_unknown_payload_is_acked_and_its_dead_button_removed(monkeypatch):
    monkeypatch.setenv("AF_TEST_TG", "tok")
    calls = []
    out = telegram.tap(CFG, tap_msg("bogus:3"),
                       lambda: pytest.fail("an unknown payload never reaches the router"),
                       call=fake_call(calls))
    assert out is None
    assert calls[0][1]["text"] == "unknown button: bogus:3"
    assert json.loads(calls[1][1]["reply_markup"]) == {"inline_keyboard": []}


def test_a_tap_without_a_token_does_nothing(monkeypatch):
    monkeypatch.delenv("AF_TEST_TG", raising=False)
    assert telegram.tap(CFG, tap_msg("retry:3"), lambda: "x", call=lambda *a: None) is None


# --- through the serve loop ---------------------------------------------------------

class Svc:
    def __init__(self, outcome):
        self.outcome, self.seen = outcome, []

    def queue_reply(self, text, msg):
        self.seen.append(text)
        return self.outcome


def test_handle_one_routes_a_tap_like_a_typed_reply(tmp_path, monkeypatch):
    monkeypatch.setenv("AF_TEST_TG", "tok")
    s = SimpleNamespace(state_dir=tmp_path / "state")
    calls = []
    svc = Svc("3: running again")
    out = serve.handle_one(s, CFG, "telegram", tap_msg("retry:3"), services=svc,
                           send=lambda *a, **k: pytest.fail("a tap never sends a new message"),
                           call=fake_call(calls))
    assert out == "3: running again" and svc.seen == ["retry 3"]
    assert [m for m, _ in calls] == ["answerCallbackQuery", "editMessageReplyMarkup",
                                     "editMessageText"]
    assert "tap retry:3" in (s.state_dir / "chat.log").read_text(encoding="utf-8")


def test_handle_one_still_drops_a_strangers_tap(tmp_path, monkeypatch):
    monkeypatch.setenv("AF_TEST_TG", "tok")
    s = SimpleNamespace(state_dir=tmp_path / "state")
    calls = []
    stranger = Message("telegram", "999", "9", "retry 3",
                       callback={"id": "cbq1", "message_id": 77, "data": "retry:3",
                                 "text": "digest"})
    out = serve.handle_one(s, CFG, "telegram", stranger,
                           services=Svc("x"), call=fake_call(calls))
    assert out is None and calls == []
