"""Integration checks for first-class Antigravity (agy) overseer support."""

import argparse
from pathlib import Path
from types import SimpleNamespace

from agentflow_agents import catalog, specs
from agentflow_loop.cli_commands import capabilities, persona

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_agy_skills_lint_clean_and_have_no_catalog_dupes():
    skills_dir = REPO_ROOT / ".agents" / "skills"
    for name in ("agy-loop", "agentflow-harness"):
        skill_file = skills_dir / name / "SKILL.md"
        assert skill_file.is_file(), f"missing {skill_file}"
        result = specs.lint(skill_file)
        assert result.findings == []
        assert len(result.specs) == 1
        assert result.specs[0].name == name
        assert result.specs[0].runs_on == ["agy"]

    cat = catalog.scan(catalog.default_roots(home=REPO_ROOT / ".no-home", project=REPO_ROOT))
    assert cat.dupes() == []
    assert [f for f in cat.failures if skills_dir in Path(f.path).parents] == []
    assert cat.canonical("prompt", "agy-loop") is not None
    assert cat.canonical("prompt", "agentflow-harness") is not None


def test_capabilities_cli_accepts_shim_to_agy():
    parser = argparse.ArgumentParser(prog="agentflow")
    sub = parser.add_subparsers(dest="cmd", required=True)
    capabilities.add_parser(sub)
    ns = parser.parse_args(["capabilities", "shim", "overseer", "--to", "agy"])
    assert ns.capabilities_cmd == "shim"
    assert ns.ref == "overseer"
    assert ns.to == "agy"


def test_agy_resume_prompt_and_launcher_exist():
    resume = REPO_ROOT / "docs" / "overseer-resume" / "agy-resume.md"
    readme = REPO_ROOT / "docs" / "overseer-resume" / "README.md"
    launcher = REPO_ROOT / "scripts" / "overseer-cmd" / "overseer-agy.cmd"
    assert resume.is_file()
    assert launcher.is_file()

    resume_text = resume.read_text(encoding="utf-8")
    assert ".agents/skills/agy-loop/SKILL.md" in resume_text
    assert ".agents/skills/agentflow-harness/SKILL.md" in resume_text
    assert "agentflow://overseer/persona" in resume_text

    assert "agy-resume.md" in readme.read_text(encoding="utf-8")

    launcher_text = launcher.read_text(encoding="utf-8")
    assert "overseer-agy.lock" in launcher_text
    assert "agy-resume.md" in launcher_text
    assert "ANTIGRAVITY_CLI_PATH" in launcher_text


def test_persona_show_succeeds_when_machine_roots_deny_access(monkeypatch, capsys, tmp_path):
    blocked_dir = catalog.devin_agents_dir(tmp_path)
    orig_exists = Path.exists

    def guarded_exists(self):
        if self == blocked_dir:
            raise PermissionError("Access is denied")
        return orig_exists(self)

    monkeypatch.setattr(Path, "exists", guarded_exists)
    args = SimpleNamespace(name="overseer", project=REPO_ROOT, workspace=None, home=tmp_path)
    rc = persona.dispatch(args)
    out = capsys.readouterr().out
    assert rc == 0
    assert "You are overseer." in out
    assert "overseer terminal" in out
