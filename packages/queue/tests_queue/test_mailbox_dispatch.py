"""Mailbox as every run's default channel (step 2): a dispatched run gets the hub, the token
file and its own name in its environment, Claude runs' MCP servers get the same, and Devin
runs may `mailbox read`/`mailbox send` without a directive declaring it - never `serve`."""

import json
from unittest.mock import MagicMock, patch

from directive_queue_mcp import config, mailbox_client as mc, runner, service
from tests_queue.test_service import add_directive, ws  # noqa: F401  (fixture)


def cfg(tmp_path, monkeypatch, body='[mailbox]\nhub_url = ["http://a:8789", "http://b:8789"]\n'
                                   'token_file = "/t/mailbox.token"\n'):
    p = tmp_path / "agentflow.toml"
    p.write_text(body, encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(p))
    for var in ("AGENTFLOW_MAILBOX_HUB", "AGENTFLOW_MAILBOX_TOKEN_FILE", "AGENTFLOW_AGENT"):
        monkeypatch.delenv(var, raising=False)


def test_run_names_are_the_assignee_on_its_install():
    assert mc.run_name("devin", "personal-laptop") == "devin-personal-laptop"
    assert mc.run_name("claude-tower", "tower-b") == "claude-tower-tower-b"
    assert mc.run_name("devin-laptop", "laptop") == "devin-laptop"         # no doubling
    assert mc.run_name("devin", "") == "devin"
    assert mc.run_name("devin", "A Very Long Install Name That Goes On And On") == \
        "devin-a-very-long-install-name-that-goes"          # 40 chars, the hub's limit


def test_run_env_carries_hub_token_and_name(tmp_path, monkeypatch):
    cfg(tmp_path, monkeypatch)
    assert mc.run_env("devin-overseer") == {
        "AGENTFLOW_MAILBOX_HUB": "http://a:8789,http://b:8789",
        "AGENTFLOW_MAILBOX_TOKEN_FILE": "/t/mailbox.token",
        "AGENTFLOW_AGENT": "devin-overseer"}


def test_no_mailbox_config_adds_nothing(tmp_path, monkeypatch):
    cfg(tmp_path, monkeypatch, body='[install]\nname = "x"\n')
    assert mc.run_env("devin") == {}
    monkeypatch.delenv("AGENTFLOW_CONFIG")
    assert mc.run_env("devin") == {}


def test_launch_merges_the_extra_env_over_the_clean_one(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "clean_env", lambda: {"PATH": "p", "AGENTFLOW_DISPATCHED": "1"})
    with patch("directive_queue_mcp.runner.subprocess.Popen", return_value=MagicMock(pid=1)) as po:
        runner.launch(["x"], tmp_path, tmp_path / "r.log", extra_env={"AGENTFLOW_AGENT": "devin-l"})
    env = po.call_args.kwargs["env"]
    assert env == {"PATH": "p", "AGENTFLOW_DISPATCHED": "1", "AGENTFLOW_AGENT": "devin-l",
                   **runner.NO_BROWSER_ENV}
    with patch("directive_queue_mcp.runner.subprocess.Popen", return_value=MagicMock(pid=1)) as po:
        runner.launch(["x"], tmp_path, tmp_path / "r.log")
    assert po.call_args.kwargs["env"] == {"PATH": "p", "AGENTFLOW_DISPATCHED": "1",
                                         **runner.NO_BROWSER_ENV}


def test_a_claude_runs_mcp_server_gets_the_mailbox_env(tmp_path):
    path = runner.write_mcp_config(tmp_path / "m.json", "claude-dispatched",
                                   {"AGENTFLOW_AGENT": "claude-personal-laptop"})
    env = json.loads(path.read_text(encoding="utf-8"))["mcpServers"]["directive-queue"]["env"]
    assert env["DQ_ACTOR"] == "claude-dispatched"
    assert env["AGENTFLOW_AGENT"] == "claude-personal-laptop"


def test_a_dispatch_carries_the_mailbox_env(ws, tmp_path, monkeypatch):  # noqa: F811
    repo, _ = ws
    add_directive(repo, "Queued", "claude")
    cfg(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "INSTALL_NAME", "personal-laptop")
    seen = {}
    monkeypatch.setattr(runner, "launch",
                        lambda cmd, cwd, log, **kw: seen.update(kw) or MagicMock(pid=999, poll=lambda: None))
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    assert seen["extra_env"]["AGENTFLOW_AGENT"] == "claude-personal-laptop"
    assert seen["extra_env"]["AGENTFLOW_MAILBOX_HUB"] == "http://a:8789,http://b:8789"
    mcp = next((tmp_path / "logs").rglob("*.mcp.json"))
    env = json.loads(mcp.read_text(encoding="utf-8"))["mcpServers"]["directive-queue"]["env"]
    assert env["AGENTFLOW_AGENT"] == "claude-personal-laptop"


def test_devin_runs_may_read_and_send_mail_but_never_serve_a_hub():
    rules = json.loads((runner.Path(config.__file__).resolve().parents[1] / "devin_rules.json")
                       .read_text(encoding="utf-8"))
    flat = json.dumps(rules)
    for rule in ("Exec(uv run agentflow mailbox read)", "Exec(uv run agentflow mailbox send)"):
        assert rule in config.DEVIN_ALLOW_RULES and rule in flat
    assert "Exec(uv run agentflow mailbox)" not in flat                # prefix would admit serve
    assert not any("mailbox serve" in r for r in config.DEVIN_ALLOW_RULES)
