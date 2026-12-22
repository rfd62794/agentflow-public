"""TUI phase B1: the command line is a chat adapter (B1-B3)."""

import asyncio
from types import SimpleNamespace

from agentflow_loop import tui_command, watch
from agentflow_loop.tui_command import HOLD_TEXT, CommandLine
from directive_queue_mcp import config as queue_config
from tests_loop.test_watch import settings  # noqa: F401  (fixture)


def fake(kinds=None):
    sent = []
    kinds = kinds or {}

    def handle(text):
        sent.append(text)
        return f"reply to {text}"

    return CommandLine(handle=handle, classify=lambda t: (kinds.get(t, "ask"), t)), sent


def test_a_known_command_goes_straight_through():
    cl, sent = fake({"status": "status", "? 8": "reply"})
    out = cl.submit("status")
    assert (out.sent, out.reply, sent) == (True, "reply to status", ["status"])
    assert cl.submit("? 8").sent and sent[-1] == "? 8"


def test_free_text_is_held_until_enter_again_or_an_explicit_ask():
    cl, sent = fake()
    first = cl.submit("why is the tower quiet")
    assert (first.sent, first.reply, sent) == (False, HOLD_TEXT, [])
    again = cl.submit("why is the tower quiet")
    assert again.sent and sent == ["why is the tower quiet"]
    cl.submit("something else")                                  # held, and the hold moves on
    assert cl.submit("ask what changed").sent and sent[-1] == "what changed"
    assert len(sent) == 2


def test_ask_plus_is_an_explicit_ask_that_keeps_its_escalation_marker():
    """`ask+ ` never holds and rides through to the router intact - the marker is
    what makes the Companion turn use [chat] escalate_model (companion.model_for strips it)."""
    cl, sent = fake({"status": "status"})
    out = cl.submit("ask+ is this worth a sonnet look")
    assert (out.sent, out.kind, sent) == (True, "ask", ["ask+ is this worth a sonnet look"])
    out = cl.submit("status")
    assert out.sent and sent[-1] == "status"                    # verbs are unaffected


def test_history_and_a_failing_router():
    cl = CommandLine(handle=lambda t: 1 / 0, classify=lambda t: ("status", ""))
    out = cl.submit("status")
    assert out.sent and out.reply.startswith("error:")
    cl.submit("status")
    cl.submit("power low")
    assert (cl.recall(1), cl.recall(2), cl.recall(3)) == ("power low", "status", "")


def test_the_real_router_is_reached_as_the_installs_human_with_its_refusals(monkeypatch):
    seen = {}

    class Services:
        def status(self):
            return "all quiet"

        def queue_reply(self, text, msg):
            seen["reply"] = (text, msg.channel, msg.user)
            return "no decision 8 is waiting"

        def queue_action(self, text, msg):
            seen["action"] = (text, msg.user)
            return "DemoRepo / X.md: Approved"

    monkeypatch.setattr(queue_config, "human_actor", lambda base, env=None: "robert-claude-laptop")
    cl = tui_command.for_install(object(), services=Services())
    assert cl.submit("status").reply == "all quiet"
    out = cl.submit("? 8")
    assert out.reply == "no decision 8 is waiting"                # a refusal, verbatim
    assert seen["reply"] == ("? 8", "tui", "robert-claude-laptop")
    out = cl.submit("approve 3")                        # Queue_Numbered_Actions: a queue verb
    assert out.sent and out.reply == "DemoRepo / X.md: Approved"
    assert seen["action"] == ("approve 3", "robert-claude-laptop")


def test_the_window_types_a_command_and_shows_the_reply_in_the_feed(settings, monkeypatch):  # noqa: F811
    monkeypatch.setattr(queue_config, "DISPATCH_LOG_DIR", settings.dispatch_logs)
    cl, sent = fake({"status": "status"})
    app = watch.WatchApp(settings, pid_alive=lambda *a: False, command=cl, threaded=False)

    async def _go():
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            await pilot.press(":")
            for ch in "status":
                await pilot.press(ch)
            await pilot.press("enter")
            await pilot.pause()
            feed = "\n".join(str(getattr(line, "text", line))
                             for line in app.query_one("#feed").lines)
            assert "› status" in feed and "reply to status" in feed
            assert sent == ["status"]
            await pilot.press("up")                              # history recall
            assert app.query_one("#command").value == "status"
            await pilot.press("escape")
            await pilot.press("q")
            await pilot.pause()
            assert not app.is_running

    asyncio.run(_go())


def test_at_devin_and_at_opus_mail_the_hidden_workers(settings, monkeypatch):  # noqa: F811
    """`@devin`/`@opus` in the command line are mail to the hidden workers, not
    an install relay - the router never sees them."""
    from directive_queue_mcp import mailbox_client
    sent = []
    monkeypatch.setattr(mailbox_client, "settings",
                        lambda env=None, block=None, actor=None:
                        SimpleNamespace(problems=[], hubs=["hub"], token_file="t", agent="x"))
    monkeypatch.setattr(mailbox_client, "token", lambda tf: "tok")
    monkeypatch.setattr(mailbox_client, "send",
                        lambda hubs, tok, sender, to, text: sent.append((sender, to, text)) or 9)
    cl = tui_command.for_install(settings, services=None)
    out = cl.submit("@opus check the queue")
    assert out.sent and "mailed to" in out.reply
    assert sent[0][1].startswith("robert-claude") and sent[0][2] == "check the queue"
    cl.submit("@devin anything stalled?")
    assert sent[1][1].startswith("devin") and "-overseer" in sent[1][1]


def test_at_worker_with_no_mailbox_says_so(settings, monkeypatch):  # noqa: F811
    from directive_queue_mcp import mailbox_client
    monkeypatch.setattr(mailbox_client, "settings",
                        lambda env=None, block=None, actor=None:
                        SimpleNamespace(problems=["no hub"], hubs=[], token_file="", agent="x"))
    cl = tui_command.for_install(settings, services=None)
    out = cl.submit("@opus hi")
    assert out.sent and "not configured" in out.reply
