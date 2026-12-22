"""`agentflow intro`: the install introduces itself in plain language, from facts only."""

from types import SimpleNamespace

from agentflow_loop import intro
from agentflow_loop.config import Pulse


def laptop(tmp_path, **over):
    s = SimpleNamespace(
        name="personal-laptop", state_dir=tmp_path / "state", source=tmp_path / "agentflow.toml",
        protected=frozenset(), pulse=Pulse(levels=("flow", "attention"), flow_minutes=(3, 5)),
        collective={"fastpath_port": 8788, "fastpath_token_file": "t",
                    "peers": [{"install": "tower-b"}, {"install": "claude-cloud"}]})
    s.__dict__.update(over)
    return s


CAPS = [("agents", "claude", True, ""), ("agents", "devin", True, ""),
        ("agents", "openclaw", False, "x"), ("adapters", "telegram", True, ""),
        ("adapters", "slack", False, "not configured")]


def test_a_full_install_introduces_itself_in_one_paragraph(tmp_path):
    (tmp_path / "agentflow.toml").write_text('[mailbox]\nhub_url = "http://h:8789"\n',
                                             encoding="utf-8")
    f = intro.facts(laptop(tmp_path), caps=CAPS, live_runs=2, waiting=3, power_mode="normal",
                    system="Windows")
    assert intro.text(f) == (
        "I am personal-laptop, an AgentFlow install on Windows. "
        "I run the pulse (flow, attention) every 3-5 minutes, chat on Telegram, answer peers on "
        "the fast path (port 8788) and dispatch Claude and Devin runs. "
        "My peers: tower-b, claude-cloud. "
        "Talk to me: Telegram, Claude Desktop (the agentflow MCP server), `agentflow chat`, or "
        "the mailbox as robert-claude. "
        "Right now: 2 runs live, 3 rows waiting on Robert, power normal.")


def test_a_bare_install_still_says_who_it_is_and_what_it_cannot_read(tmp_path):
    s = laptop(tmp_path, collective={}, pulse=Pulse(levels=("flow",), flow_minutes=(5, 5)))
    f = intro.facts(s, caps=[], live_runs=0, waiting=1, power_mode="normal", system="Linux")
    f.update(live_runs=None, power=None)                    # what a failed read leaves
    text = intro.text(f)
    assert text.startswith("I am personal-laptop, an AgentFlow install on Linux. "
                           "I run the pulse (flow) every 5 minutes.")
    assert "My peers: none configured." in text
    assert "Talk to me: Claude Desktop (the agentflow MCP server), or `agentflow chat`." in text
    assert "Right now: ? runs live, 1 row waiting on Robert, power ?." in text


def test_the_readers_never_raise(tmp_path):
    s = laptop(tmp_path, protected=None)            # breaks the decisions filter on purpose
    f = intro.facts(s, caps=CAPS, power_mode="low", system="Darwin")
    assert f["os"] == "macOS" and f["waiting"] is None
    assert "power low" in intro.text(f)
