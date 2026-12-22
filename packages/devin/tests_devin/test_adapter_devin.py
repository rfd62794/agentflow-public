import json
import logging
from pathlib import Path

import pytest

from devin_cli_mcp.adapters import devin


def test_argv_puts_prompt_file_before_dash_p():
    argv = devin.build_argv(Path("p.txt"), None, None, None)
    assert argv.index("--prompt-file") < argv.index("-p")
    assert "--respect-workspace-trust" in argv
    assert argv[argv.index("--respect-workspace-trust") + 1] == "false"


def test_argv_includes_model_and_export_when_given():
    argv = devin.build_argv(Path("p.txt"), None, "swe-2-high", Path("e.md"))
    assert argv[argv.index("--model") + 1] == "swe-2-high"
    assert argv[argv.index("--export") + 1] == str(Path("e.md"))


def test_argv_omits_model_when_not_given():
    assert "--model" not in devin.build_argv(Path("p.txt"), None, None, None)


def test_argv_resumes_a_session_instead_of_starting_one():
    argv = devin.build_argv(Path("p.txt"), None, None, None, resume_session="fixed-spoonbill")
    assert argv[argv.index("--resume") + 1] == "fixed-spoonbill"


def _polluted_base(tmp_path):
    """The shape found in a real base config: malformed 'always allow' fragments
    and unrestricted Fetch — none of it may reach a dispatched config."""
    base = tmp_path / "base.json"
    base.write_text(
        json.dumps(
            {
                "version": 3,
                "devin": {"theme": "dark"},
                "shell": "pwsh",
                "theme_mode": "dark",
                "permissions": {
                    "allow": [
                        "Exec(15344,19900,20396,12420)",
                        "Exec(Length=$_.Length})",
                        "Exec(@($files)",
                        "Exec(@')",
                        "Fetch(domain:*)",
                    ],
                    "deny": ["Exec(git push --force)"],
                },
            }
        ),
        encoding="utf-8",
    )
    return base


def test_write_config_does_not_inherit_base_permissions(tmp_path, monkeypatch):
    monkeypatch.setattr(devin.config, "DEVIN_BASE_CONFIG", _polluted_base(tmp_path))
    worktree = tmp_path / "wt"
    out = devin.write_config(tmp_path / "run.json", worktree)
    payload = json.loads(out.read_text(encoding="utf-8"))
    allow = payload["permissions"]["allow"]
    deny = payload["permissions"]["deny"]
    for inherited in (
        "Exec(15344,19900,20396,12420)",
        "Exec(Length=$_.Length})",
        "Exec(@($files)",
        "Exec(@')",
        "Fetch(domain:*)",
    ):
        assert inherited not in allow
    assert "Exec(git push --force)" not in deny
    assert f"Write({worktree})" in allow
    assert deny, "deny rules must be present"


def test_write_config_preserves_non_permission_keys(tmp_path, monkeypatch):
    monkeypatch.setattr(devin.config, "DEVIN_BASE_CONFIG", _polluted_base(tmp_path))
    out = devin.write_config(tmp_path / "run.json", tmp_path / "wt")
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["version"] == 3
    assert payload["devin"] == {"theme": "dark"}
    assert payload["shell"] == "pwsh"
    assert payload["theme_mode"] == "dark"


def test_write_config_drops_and_logs_a_malformed_rule(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(devin.config, "DEVIN_BASE_CONFIG", tmp_path / "missing.json")
    monkeypatch.setattr(devin, "ALLOW_RULES", ["Exec(git status)", "not a rule"])
    with caplog.at_level(logging.WARNING):
        out = devin.write_config(tmp_path / "run.json", tmp_path / "wt")
    allow = json.loads(out.read_text(encoding="utf-8"))["permissions"]["allow"]
    assert "Exec(git status)" in allow
    assert "not a rule" not in allow
    assert any("not a rule" in r.message for r in caplog.records)


def test_write_config_grants_the_queue_tools_the_prompt_promises(tmp_path, monkeypatch):
    """The prompt tells the agent to report through set_directive_status; the
    config must allow it or the run dies a permission death at its last step."""
    monkeypatch.setattr(devin.config, "DEVIN_BASE_CONFIG", tmp_path / "missing.json")
    out = devin.write_config(tmp_path / "run.json", tmp_path / "wt")
    allow = json.loads(out.read_text(encoding="utf-8"))["permissions"]["allow"]
    assert "mcp__directive-queue__get_directive_status" in allow
    assert "mcp__directive-queue__set_directive_status" in allow


def test_write_config_refuses_a_corrupt_base(tmp_path, monkeypatch):
    base = tmp_path / "base.json"
    base.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(devin.config, "DEVIN_BASE_CONFIG", base)
    with pytest.raises(devin.ConfigError):
        devin.write_config(tmp_path / "run.json", tmp_path / "wt")
