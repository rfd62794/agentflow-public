"""Tests for Antigravity (`agy`) MCP registration and doctor check (`agentflow_loop.agy_setup`)."""

import argparse
import json
from types import SimpleNamespace

from agentflow_loop import agy_setup, doctor
from agentflow_loop.cli_commands import overseer


def _settings(tmp_path):
    return SimpleNamespace(
        name="personal-laptop",
        workspace=tmp_path / "ws",
        state_dir=tmp_path / "state",
        source=tmp_path / "agentflow.toml",
    )


def test_overseer_actor_maps_known_installs_and_custom_names():
    assert agy_setup.overseer_actor("agy", "personal-laptop") == "agy-laptop-overseer"
    assert agy_setup.overseer_actor("agy", "tower-b") == "agy-tower-overseer"
    assert agy_setup.overseer_actor("agy", "towera") == "agy-towera-overseer"
    assert agy_setup.overseer_actor("claude", "personal-laptop") == "claude-laptop-overseer"
    assert agy_setup.overseer_actor("agy", "My Box!") == "agy-my-box-overseer"
    assert agy_setup.overseer_actor("agy", "") == "agy-local-overseer"


def test_agy_mcp_entry_uses_forward_slashes_and_expected_env(tmp_path):
    entry = agy_setup.agy_mcp_entry(
        repo_root=tmp_path / "AgentFlow",
        workspace=tmp_path / "ws",
        config_path=tmp_path / "AgentFlow" / "agentflow.toml",
        state_dir=tmp_path / "state",
        actor="agy-laptop-overseer",
    )
    assert "\\" not in entry["command"]
    assert entry["command"].endswith("/.venv/Scripts/python.exe")
    assert entry["args"] == ["-m", "directive_queue_mcp.server"]
    assert entry["env"]["DQ_ACTOR"] == "agy-laptop-overseer"
    assert "\\" not in entry["env"]["WORKSPACE_ROOT"]
    assert "\\" not in entry["env"]["AGENTFLOW_CONFIG"]
    assert entry["env"]["DISPATCH_LOG_DIR"].endswith("/dispatch_logs")


def test_write_agy_mcp_preserves_siblings_and_is_idempotent(tmp_path):
    cfg = agy_setup.agy_mcp_config_path(tmp_path)
    cfg.parent.mkdir(parents=True)
    cfg.write_text(json.dumps({
        "theme": "dark",
        "mcpServers": {"other-server": {"command": "node", "args": ["s.js"]}},
    }), encoding="utf-8")

    entry = agy_setup.agy_mcp_entry(
        repo_root=tmp_path / "AgentFlow",
        workspace=tmp_path / "ws",
        config_path=tmp_path / "agentflow.toml",
        state_dir=tmp_path / "state",
        actor="agy-laptop-overseer",
    )
    res1 = agy_setup.write_agy_mcp(cfg, entry)
    assert res1 == {"path": str(cfg), "actor": "agy-laptop-overseer", "changed": True}
    written = json.loads(cfg.read_text(encoding="utf-8"))
    assert written["theme"] == "dark"
    assert written["mcpServers"]["other-server"] == {"command": "node", "args": ["s.js"]}
    assert written["mcpServers"]["directive-queue"] == entry

    res2 = agy_setup.write_agy_mcp(cfg, entry)
    assert res2 == {"path": str(cfg), "actor": "agy-laptop-overseer", "changed": False}


def test_check_agy_mcp_handles_missing_malformed_and_registered(tmp_path):
    ok, msg = agy_setup.check_agy_mcp(tmp_path)
    assert ok is True and "not registered" in msg

    cfg = agy_setup.agy_mcp_config_path(tmp_path)
    cfg.parent.mkdir(parents=True)
    cfg.write_text("{not-json", encoding="utf-8")
    ok_bad, msg_bad = agy_setup.check_agy_mcp(tmp_path)
    assert ok_bad is True and "not registered" in msg_bad

    entry = agy_setup.agy_mcp_entry(
        repo_root=tmp_path / "AgentFlow",
        workspace=tmp_path / "ws",
        config_path=tmp_path / "agentflow.toml",
        state_dir=tmp_path / "state",
        actor="agy-tower-overseer",
    )
    import pytest
    with pytest.raises(ValueError, match="unreadable or invalid JSON"):
        agy_setup.write_agy_mcp(cfg, entry)
    cfg.unlink()
    agy_setup.write_agy_mcp(cfg, entry)
    ok_reg, msg_reg = agy_setup.check_agy_mcp(tmp_path)
    assert ok_reg is True and "actor=agy-tower-overseer" in msg_reg


def test_overseer_cli_agy_mcp_dry_run_vs_apply(tmp_path, monkeypatch, capsys):
    st = _settings(tmp_path)
    monkeypatch.setattr("agentflow_loop.cli_commands.overseer.load_settings", lambda: st)
    parser = argparse.ArgumentParser(prog="agentflow")
    sub = parser.add_subparsers(dest="cmd", required=True)
    overseer.add_parser(sub)

    cfg = agy_setup.agy_mcp_config_path(tmp_path)
    dry_args = parser.parse_args(["overseer", "agy-mcp", "--home", str(tmp_path)])
    assert overseer.dispatch(dry_args) == 0
    assert not cfg.exists()
    assert "dry-run:" in capsys.readouterr().out

    apply_args = parser.parse_args(["overseer", "agy-mcp", "--apply", "--home", str(tmp_path)])
    assert overseer.dispatch(apply_args) == 0
    assert cfg.is_file()
    out = capsys.readouterr().out
    assert "directive-queue MCP updated" in out
    assert json.loads(cfg.read_text(encoding="utf-8"))["mcpServers"]["directive-queue"]["env"]["DQ_ACTOR"] == "agy-laptop-overseer"


def test_doctor_antigravity_checks_includes_mcp_line(tmp_path):
    (tmp_path / ".gemini").mkdir()
    (tmp_path / ".gemini" / "oauth_creds.json").write_text('{"t": 1}', encoding="utf-8")
    st = _settings(tmp_path)
    lines = doctor.antigravity_checks(st, which=lambda _: "/x/agy", home=tmp_path)
    assert any(ok is True and "directive-queue MCP" in msg for ok, msg in lines)
