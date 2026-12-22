"""The mailbox hello: the intro posted to all, only when its stable part changed."""

from types import SimpleNamespace

from agentflow_loop import intro, levels

F = {"name": "personal-laptop", "os": "Windows", "pulse_levels": ["flow"], "pulse_minutes": "5",
     "telegram": True, "slack": False, "fastpath_port": 8788, "agents": ["claude"], "peers": [],
     "mailbox_as": "robert-claude-laptop", "live_runs": 2, "waiting": 3, "power": "normal"}


def test_a_hello_goes_out_once_per_change_and_ignores_the_live_numbers(tmp_path):
    st = SimpleNamespace(state_dir=tmp_path)
    sent = []
    send = lambda actor, to, text: sent.append((actor, to, text)) or len(sent)   # noqa: E731
    assert intro.hello(st, f=F, send=send).startswith("hello: sent #1 to all as ")
    assert sent[0][1] == "all" and sent[0][2] == intro.text(F)
    busier = {**F, "live_runs": 5, "waiting": 0, "power": "low"}           # live status only
    assert intro.hello(st, f=busier, send=send) == "hello: unchanged since the last one"
    moved = {**F, "peers": ["tower-b"]}                                  # identity changed
    assert intro.hello(st, f=moved, send=send).startswith("hello: sent #2")
    assert intro.hello(st, f=moved, send=send, force=True).startswith("hello: sent #3")
    assert "Right now" not in intro.stable_text(F) and "Right now" in intro.text(F)


def test_a_failed_send_is_retried_next_time_and_never_raises(tmp_path):
    st = SimpleNamespace(state_dir=tmp_path)

    def down(*a):
        raise OSError("hub unreachable")

    assert intro.hello(st, f=F, send=down) == "hello: not sent (hub unreachable)"
    assert not (tmp_path / intro.HELLO_STATE).exists()          # a failure records nothing
    assert intro.hello(st, f=F, send=lambda *a: 7).startswith("hello: sent #7 to all as ")


def test_the_flow_level_says_hello_only_when_opted_in(tmp_path):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[mailbox]\nhub_url = "http://h:8789"\n', encoding="utf-8")
    assert levels._mailbox_hello_on(SimpleNamespace(source=cfg)) is False
    cfg.write_text('[mailbox]\nhub_url = "http://h:8789"\nhello = true\n', encoding="utf-8")
    assert levels._mailbox_hello_on(SimpleNamespace(source=cfg)) is True
    assert levels._mailbox_hello_on(SimpleNamespace()) is False
