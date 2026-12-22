"""Tests for `agentflow overseer brief` and opt-in `OVERSEER_AGY` logon hook."""

import argparse
import json
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import config, overseer_brief
from agentflow_loop.cli_commands import overseer

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_detect_harness_from_env():
    assert overseer_brief.detect_harness({"ANTIGRAVITY_AGENT": "1"}) == "agy"
    assert overseer_brief.detect_harness({"ANTIGRAVITY_CONVERSATION_ID": "abc"}) == "agy"
    assert overseer_brief.detect_harness({"CLAUDECODE": "1"}) == "claude"
    assert overseer_brief.detect_harness({"CLAUDE_CODE_SESSION_ID": "sid"}) == "claude"
    assert overseer_brief.detect_harness({"DEVIN_SESSION_ID": "d1"}) == "devin"
    assert overseer_brief.detect_harness({}) == "agy"


def test_build_brief_loads_persona_skills_and_handles_handoff(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "overseer-handoff.md").write_text("power: normal\n", encoding="utf-8")
    st = SimpleNamespace(
        name="personal-laptop",
        state_dir=state_dir,
        protected=frozenset({"ProtectedLists"}),
    )

    brief_claude = overseer_brief.build_brief(project=REPO_ROOT, harness="claude", settings=st)
    assert brief_claude["actor_hint"] == "claude-laptop-overseer"
    assert "You are overseer." in brief_claude["persona"]
    assert "# /claude-loop" in brief_claude["loop_skill"]
    assert brief_claude["handoff"] == "power: normal"
    assert brief_claude["protected_repos"] == ["ProtectedLists"]

    brief_devin = overseer_brief.build_brief(project=REPO_ROOT, harness="devin", settings=st)
    assert brief_devin["actor_hint"] == "devin-laptop-overseer"
    assert "# /overseer-loop" in brief_devin["loop_skill"]

    # Agy skill + guide preference when present in project
    proj = tmp_path / "proj"
    (proj / "packages" / "agents" / "agentflow_agents" / "defs" / "personas").mkdir(parents=True)
    (proj / "packages" / "agents" / "agentflow_agents" / "defs" / "personas" / "overseer.md").write_text(
        "---\ncharter: test charter\n---\nYou are overseer.\n", encoding="utf-8")
    (proj / ".agents" / "skills" / "agy-loop").mkdir(parents=True)
    (proj / ".agents" / "skills" / "agy-loop" / "SKILL.md").write_text(
        "---\nname: agy-loop\n---\n# /agy-loop\nBody.\n", encoding="utf-8")
    (proj / ".agents" / "skills" / "agentflow-harness").mkdir(parents=True)
    (proj / ".agents" / "skills" / "agentflow-harness" / "SKILL.md").write_text(
        "---\nname: agentflow-harness\n---\n# Harness Guide\n", encoding="utf-8")

    # Simulate sandbox PermissionError reading handoff: brief must still succeed
    orig_read_text = Path.read_text

    def guarded_read_text(self, *a, **kw):
        if self.name == "overseer-handoff.md":
            raise PermissionError("sandbox denied")
        return orig_read_text(self, *a, **kw)

    monkeypatch.setattr(Path, "read_text", guarded_read_text)
    brief_agy = overseer_brief.build_brief(project=proj, harness="agy", settings=st)
    assert brief_agy["actor_hint"] == "agy-laptop-overseer"
    assert brief_agy["persona_charter"] == "test charter"
    assert brief_agy["loop_skill"].startswith("# /agy-loop")
    assert brief_agy["harness_guide"].startswith("# Harness Guide")
    assert brief_agy["handoff"] == ""


def test_render_brief_contains_expected_sections():
    brief = overseer_brief.build_brief(project=REPO_ROOT, harness="devin", settings=None)
    rendered = overseer_brief.render_brief(brief)
    for heading in ("## Identity & Install", "## Directive-Queue MCP", "## Overseer Persona", "## Loop Skill"):
        assert heading in rendered


def test_overseer_cli_brief_works_without_config_toml(monkeypatch, capsys):
    def no_cfg():
        raise config.ConfigError("no agentflow.toml")

    monkeypatch.setattr(config, "load", no_cfg)
    parser = argparse.ArgumentParser(prog="agentflow")
    sub = parser.add_subparsers(dest="cmd", required=True)
    overseer.add_parser(sub)

    args = parser.parse_args(["overseer", "brief", "--harness", "agy", "--project", str(REPO_ROOT), "--json"])
    assert overseer.dispatch(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["harness"] == "agy"
    assert payload["install"] == "unknown"
    assert "whoami" in payload["mcp_tools"]
    assert "agentflow://overseer/persona" in payload["mcp_resources"]


def test_logon_script_has_opt_in_agy_guard_without_paren_block():
    text = (REPO_ROOT / "scripts" / "overseer-cmd" / "overseers-at-logon.cmd").read_text(encoding="utf-8")
    assert 'if not "%OVERSEER_AGY%"=="1" exit /b 0' in text
    assert 'call :open agy "Agy (overseer) - %COMPUTERNAME%" "%HERE%overseer-agy.cmd"' in text
