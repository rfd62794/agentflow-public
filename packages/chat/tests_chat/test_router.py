import pytest

from agentflow_chat import router
from agentflow_chat.message import Message, Reply


class Fake:
    def __init__(self):
        self.calls = []

    def _rec(self, name, *args):
        self.calls.append((name, *args))
        return f"<{name}>"

    def status(self): return self._rec("status")
    def brief(self): return self._rec("brief")
    def new_thread(self, key): self._rec("new_thread", key)
    def sync_thread(self, key): return self._rec("sync_thread", key)
    def devin(self, task, msg): return self._rec("devin", task)
    def approve_roadmap(self, repo): return self._rec("approve_roadmap", repo)
    def direction(self, repo, answer): return self._rec("direction", repo, answer)
    def approve_directive(self, repo, file): return self._rec("approve_directive", repo, file)
    def queue_list(self, repo): return self._rec("queue_list", repo)
    def queue_move(self, verb, repo, file): return self._rec("queue_move", verb, repo, file)
    def kill_run(self, repo, file): return self._rec("kill_run", repo, file)
    def queue_reply(self, text, msg): return self._rec("queue_reply", text)
    def queue_action(self, text, msg): return self._rec("queue_action", text)
    def board_reply(self, text, msg): return self._rec("board_reply", text)
    def focus(self, name): return self._rec("focus", name)
    def budget(self): return self._rec("budget")
    def power(self, mode=None, for_=None): return self._rec("power", mode, for_)
    def relay(self, install, command, msg): return self._rec("relay", install, command)
    def ask(self, msg): return self._rec("ask", msg.text)


def msg(text, channel="telegram", thread=None):
    return Message(channel, "42", "robert", text, thread)


@pytest.mark.parametrize("text,kind", [
    ("status", "status"), ("/status", "status"), ("help", "help"), ("?", "help"),
    ("/new", "new"), ("/reset", "new"), ("/sync", "sync"), ("/brief", "brief"),
    ("budget", "budget"), ("/budget", "budget"), ("what is my budget?", "ask"),
    ("power", "power"), ("/power", "power"), ("power low", "power"),
    ("power low for 90m", "power"), ("power paused", "power"), ("power normal", "power"),
    ("powerful machines", "ask"), ("low power mode?", "ask"),
    ("/focus", "focus"), ("/focus AgentFlow", "focus"),
    ("devin: RFDGameStudio: fix it", "devin"), ("/devin what is x", "devin"),
    ("approve roadmap Alpha", "roadmap"), ("/approve roadmap Alpha", "roadmap"),
    ("approve the roadmap please", "ask"),
    ("approve AgentFlow Install_Routing_Directive.md", "approve"),
    ("/approve AgentFlow Install_Routing_Directive.md", "approve"),
    ("approve AgentFlow noextension", "ask"), ("approve", "ask"),
    ("queue", "queue"), ("/queue", "queue"), ("queue AgentFlow", "queue"),
    ("what is in the queue", "ask"), ("queue: things", "ask"),
    ("requeue AgentFlow X.md", "requeue"), ("/requeue AgentFlow X.md", "requeue"),
    ("dispatch AgentFlow X.md", "dispatch"), ("done AgentFlow X.md", "done"),
    ("done AgentFlow X", "ask"), ("requeue AgentFlow", "ask"), ("done", "ask"),
    ("kill AgentFlow X.md", "kill"), ("/kill AgentFlow X.md", "kill"),
    ("kill AgentFlow", "ask"), ("kill", "ask"), ("kill the stale run", "ask"),
    ("direction AgentFlow", "direction"), ("/direction AgentFlow", "direction"),
    ("direction AgentFlow = a game studio", "direction"),
    ("direction AgentFlow=players", "direction"),
    ("direction", "ask"), ("direction of the project?", "ask"),
    ("yes P2", "board"), ("tier p3 parked", "board"), ("no P1", "board"),
    ("retry 2", "reply"), ("drop 3", "reply"), ("? 1", "reply"),
    ("approve AgentFlow Web_Queue_Actions_Directive.md", "approve"),
    ("approve Web_Queue_Actions_Directive.md", "queue_action"),
    ("/approve AgentFlow X.md", "approve"),
    ("Done AgentFlow X.md", "done"), ("requeue AgentFlow X.md", "requeue"),
    ("approve", "ask"), ("done", "ask"), ("done for today", "ask"),
    ("new plan for the site?", "ask"), ("brief me on the swarm", "ask"), ("focus on fun", "ask"),
    ("@tower status", "relay"), ("@laptop queue AgentFlow", "relay"),
    ("@tower-b runs", "relay"), ("@tower", "ask"),          # a bare @name is just text
    ("say hi @tower later", "ask"),                            # only a leading @ routes
])
def test_classify(text, kind):
    assert router.classify(text)[0] == kind


def test_payloads():
    assert router.classify("/focus AgentFlow") == ("focus", "AgentFlow")
    assert router.classify("/focus") == ("focus", "")
    assert router.classify("devin: RFD: do x") == ("devin", "RFD: do x")
    assert router.classify("approve roadmap RFDGameStudio") == ("roadmap", "RFDGameStudio")
    assert router.classify("approve AgentFlow Foo_Directive.md") == (
        "approve", "AgentFlow Foo_Directive.md")
    assert router.classify("queue") == ("queue", "")
    assert router.classify("queue AgentFlow") == ("queue", "AgentFlow")
    assert router.classify("requeue AgentFlow X.md") == ("requeue", "AgentFlow X.md")
    assert router.classify("done AgentFlow X.md") == ("done", "AgentFlow X.md")
    assert router.classify("kill AgentFlow X.md") == ("kill", "AgentFlow X.md")
    assert router.classify("direction AgentFlow") == ("direction", "AgentFlow")
    assert router.classify("direction AgentFlow = a studio") == (
        "direction", "AgentFlow=a studio")
    assert router.classify("direction AgentFlow = a=b") == ("direction", "AgentFlow=a=b")
    assert router.classify("approve Only.md") == ("queue_action", "approve Only.md")
    assert router.classify("requeue Only.md") == ("queue_action", "requeue Only.md")
    assert router.classify("power") == ("power", "")
    assert router.classify("power low for 90m") == ("power", "low for 90m")


def test_handle_routes_each_kind_to_its_service():
    s = Fake()
    assert router.handle(msg("status"), s) == Reply("<status>")
    assert router.handle(msg("yes P2"), s).text == "<board_reply>"
    assert router.handle(msg("retry 2"), s).text == "<queue_reply>"
    assert router.handle(msg("done AgentFlow X.md"), s).text == "<queue_move>"
    assert router.handle(msg("approve Only.md"), s).text == "<queue_action>"
    assert router.handle(msg("/focus AgentFlow"), s).text == "<focus>"
    assert router.handle(msg("approve roadmap Alpha"), s).text == "<approve_roadmap>"
    assert router.handle(msg("direction Alpha"), s).text == "<direction>"
    assert router.handle(msg("direction Alpha = a studio"), s).text == "<direction>"
    assert router.handle(msg("approve AgentFlow Foo.md"), s).text == "<approve_directive>"
    assert router.handle(msg("queue AgentFlow"), s).text == "<queue_list>"
    assert router.handle(msg("requeue AgentFlow Foo.md"), s).text == "<queue_move>"
    assert router.handle(msg("kill AgentFlow Foo.md"), s).text == "<kill_run>"
    assert router.handle(msg("hello there"), s).text == "<ask>"
    assert ("focus", "AgentFlow") in s.calls and ("ask", "hello there") in s.calls
    assert ("approve_roadmap", "Alpha") in s.calls
    assert ("direction", "Alpha", None) in s.calls
    assert ("direction", "Alpha", "a studio") in s.calls
    assert ("approve_directive", "AgentFlow", "Foo.md") in s.calls
    assert ("queue_list", "AgentFlow") in s.calls
    assert ("queue_move", "requeue", "AgentFlow", "Foo.md") in s.calls
    assert ("kill_run", "AgentFlow", "Foo.md") in s.calls


def test_relay_passes_the_whole_message_to_services():
    """`@install <command>` relays under the channel's own actor: the message object
    reaches services.relay unchanged, so the peer sees who actually asked."""
    s = Fake()
    m = msg("@tower status", channel="slack")
    assert router.handle(m, s).text == "<relay>"
    (kind, install, command), = [c[:3] for c in s.calls if c[0] == "relay"]
    assert (install, command) == ("tower", "status")
    # a multi-line command survives intact - the payload is split once, at the
    # first space, so the install name never eats the command's whitespace
    s = Fake()
    router.handle(msg("@tower-b queue AgentFlow\nnow"), s)
    assert ("relay", "tower-b", "queue AgentFlow\nnow") in s.calls


def test_focus_without_a_name_shows_the_current_focus():
    s = Fake()
    router.handle(msg("/focus"), s)
    assert ("focus", None) in s.calls


def test_new_thread_is_per_chat_key():
    s = Fake()
    reply = router.handle(msg("/new", thread="t1"), s)
    assert ("new_thread", "telegram:42:t1") in s.calls and "Fresh thread" in reply.text


def test_help_is_channel_neutral():
    text = router.handle(msg("help", channel="slack"), Fake()).text
    assert "Tobor" not in text and "Telegram" not in text and "yes P2" in text


def test_an_empty_brief_is_answered_in_words():
    class Empty(Fake):
        def brief(self):
            return ""
    assert "empty" in router.handle(msg("/brief"), Empty()).text


def test_status_with_nothing_waiting_says_so():
    class Nothing(Fake):
        def status(self):
            return ""
    assert router.handle(msg("status"), Nothing()).text == "nothing waiting on you"


def test_router_imports_no_adapter():
    import ast
    import pathlib
    src = pathlib.Path(router.__file__).read_text(encoding="utf-8")
    names = [n.module or "" for n in ast.walk(ast.parse(src)) if isinstance(n, ast.ImportFrom)]
    assert not any("adapters" in n or "telegram" in n or "slack" in n for n in names)


def test_budget_goes_to_the_budget_service():
    f = Fake()
    assert router.handle(msg("budget"), f).text == "<budget>" and f.calls == [("budget",)]


def test_power_routes_to_the_power_service():
    f = Fake()
    assert router.handle(msg("power"), f).text == "<power>"
    assert router.handle(msg("power low for 90m"), f).text == "<power>"
    assert ("power", None, None) in f.calls and ("power", "low", "90m") in f.calls


def test_a_power_gate_refuses_blocked_kinds_before_dispatch():
    """The router asks services.power_gate before touching a verb: a paused
    install still routes status/power/help and refuses the rest - here `devin`
    is refused without services.devin ever being called."""
    class Paused(Fake):
        def power_gate(self, kind):
            return None if kind in ("status", "power", "help") else \
                'paused since 14:30; say "power normal" to resume'
    s = Paused()
    assert router.handle(msg("status"), s).text == "<status>"
    assert router.handle(msg("power"), s).text == "<power>"
    assert router.handle(msg("help"), s).text.startswith("This chat")
    refused = router.handle(msg("devin: R: fix it"), s)
    assert "paused since" in refused.text and not any(c[0] == "devin" for c in s.calls)


def test_replies_name_the_responder():
    s = Fake()
    assert Reply("x").who == "agentflow"                       # mechanical answers
    assert router.handle(msg("status"), s).who == "agentflow"
    assert router.handle(msg("devin: R: do x"), s).who == "devin"
    assert router.handle(msg("hello there"), s).who == "claude"


def test_a_claude_prefix_addresses_the_core_like_bare_text():
    s = Fake()
    assert router.classify("claude: status") == ("status", "")
    assert router.classify("Claude: what is x?") == ("ask", "what is x?")
    assert router.classify("claude:") == ("ask", "")
    assert router.handle(msg("claude: hello"), s).text == "<ask>"
    assert ("ask", "hello") in s.calls                         # the model sees bare text
    # devin: keeps its dispatch contract, bare or behind a claude: address
    assert router.classify("devin: R: do x") == ("devin", "R: do x")
    assert router.classify("claude: devin: R: do x") == ("devin", "R: do x")
    # other agent names are never stripped - agents do not address each other
    assert router.classify("tobor: hi") == ("ask", "tobor: hi")
