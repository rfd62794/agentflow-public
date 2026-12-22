import io
from pathlib import Path

import pytest
from pydantic import ValidationError

from agentflow_agents import specs
from agentflow_agents.specs import (
    AgentSpec, ConnectorSpec, LoopSpec, ManifestError, ModelSpec, PersonaSpec,
    PromptSpec, ToolSpec, lint, load_manifest,
)
from agentflow_loop import cli

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "capabilities"


def write(tmp_path: Path, name: str, text: str) -> Path:
    p = tmp_path / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def expect_error(tmp_path: Path, name: str, text: str) -> ManifestError:
    with pytest.raises(ManifestError) as info:
        load_manifest(write(tmp_path, name, text))
    return info.value


# --- valid fixtures, all six kinds -------------------------------------------

def test_fixture_directory_validates_every_kind():
    result = lint(FIXTURES)
    assert result.ok, [str(f) for f in result.findings]
    assert result.findings == []
    assert {s.kind for s in result.specs} == set(specs.KINDS)
    # README.md has no kind: frontmatter and is skipped, not an error.
    assert len(result.specs) == 9          # one per kind, two tools (8 before pipelines)


def test_prompt_fixture_carries_its_body_and_variables():
    spec = load_manifest(FIXTURES / "prompts" / "summarize-run.md")
    assert isinstance(spec, PromptSpec)
    assert spec.role == "skill" and spec.variables == ["log_tail"]
    assert spec.body.startswith("You are the summarizer")
    assert spec.runs_on == ["claude", "devin", "agentflow"]


def test_native_skill_md_reads_as_a_skill_prompt_with_harness_keys():
    spec = load_manifest(FIXTURES / "skills" / "pdf-tools" / "SKILL.md")
    assert isinstance(spec, PromptSpec)
    assert spec.name == "pdf-tools" and spec.role == "skill"
    assert spec.harness == {"license": "Proprietary", "allowed-tools": "Bash(uv run *)"}
    assert "# PDF tools" in spec.body


def test_model_fixture():
    spec = load_manifest(FIXTURES / "models" / "claude-sonnet-5.yaml")
    assert isinstance(spec, ModelSpec)
    assert spec.family == "sonnet" and spec.context_tokens == 1_000_000
    assert spec.prices.output_per_mtok == 15.0 and spec.aliases == ["sonnet", "sonnet-5"]


def test_tool_and_connector_fixtures():
    tool = load_manifest(FIXTURES / "tools" / "queue-snapshot.yaml")
    assert type(tool) is ToolSpec and tool.side_effects == "read"
    conn = load_manifest(FIXTURES / "connectors" / "slack.yaml")
    assert isinstance(conn, ConnectorSpec) and conn.auth == ["SLACK_BOT_TOKEN"]
    assert conn.needs_of("env") == ["SLACK_BOT_TOKEN"]


def test_persona_fixture():
    spec = load_manifest(FIXTURES / "personas" / "verifier.md")
    assert isinstance(spec, PersonaSpec)
    assert spec.actor == "tobor" and spec.prompt is None and spec.body


def test_agent_fixture_composes_by_reference():
    spec = load_manifest(FIXTURES / "agents" / "run-verifier.yaml")
    assert isinstance(spec, AgentSpec)
    assert spec.prompt == "summarize-run" and spec.tools == ["queue-snapshot"]
    assert spec.model_is_lane
    assert spec.loop == LoopSpec(max_turns=4, max_minutes=10, budget="devin", stalled_minutes=20, retries=1)


def test_agent_model_may_be_a_model_slug():
    spec = AgentSpec(name="a", description="d", prompt="p", model="claude-sonnet-5")
    assert not spec.model_is_lane


# --- defaults ----------------------------------------------------------------

def test_runs_on_and_needs_default_to_fresh_empty_lists():
    a = ToolSpec(name="t", description="d", transport="script", entry="x")
    b = ToolSpec(name="u", description="d", transport="script", entry="y")
    assert a.runs_on == [] and a.needs == [] and a.source == "" and a.harness == {}
    assert a.runs_on is not b.runs_on
    assert a.side_effects == "write"   # undeclared side effects are assumed to write
    agent = AgentSpec(name="a", description="d", prompt="p", model="cheap")
    assert agent.loop == LoopSpec() and agent.loop.retries == 0 and agent.tools == []


def test_runs_on_and_needs_are_deduplicated():
    spec = PromptSpec(name="p", description="d", body="b", runs_on=["claude", "claude"],
                      needs=["env:A_B", "env:A_B"])
    assert spec.runs_on == ["claude"] and spec.needs == ["env:A_B"]


# --- invalid shapes ----------------------------------------------------------

@pytest.mark.parametrize("text, kind, needle", [
    ("kind: model\nname: m\ndescription: d\n", "model", "family"),
    ("kind: model\nname: m\ndescription: d\nfamily: f\ncontext_tokens: 0\n", "model", "context_tokens"),
    ("kind: model\nname: m\ndescription: d\nfamily: f\nprices: {input_per_mtok: -1}\n", "model", "prices.input_per_mtok"),
    ("kind: tool\nname: t\ndescription: d\nentry: x\n", "tool", "transport"),
    ("kind: tool\nname: t\ndescription: d\ntransport: carrier-pigeon\nentry: x\n", "tool", "transport"),
    ("kind: tool\nname: t\ndescription: d\ntransport: script\nentry: x\nauth: [sk-live-123]\n", "tool", "env var NAME"),
    ("kind: connector\nname: c\ndescription: d\ntransport: script\nentry: x\nauth_scheme: bearer\nauth: [T]\n",
     "connector", "transport"),
    ("kind: connector\nname: c\ndescription: d\ntransport: remote\nentry: x\nauth_scheme: bearer\n",
     "connector", "must name its secret"),
    ("kind: persona\nname: p\ndescription: d\nprompt: x\n", "persona", "actor"),
    ("kind: persona\nname: p\ndescription: d\nactor: tobor\n", "persona", "needs its prompt"),
    ("kind: agent\nname: a\ndescription: d\nprompt: p\n", "agent", "model"),
    ("kind: agent\nname: a\ndescription: d\nprompt: p\nmodel: 'Not A Slug'\n", "agent", "model"),
    ("kind: agent\nname: a\ndescription: d\nprompt: p\nmodel: cheap\ntools: [t, t]\n", "agent", "listed twice"),
    ("kind: agent\nname: a\ndescription: d\nprompt: p\nmodel: cheap\nloop: {max_turns: 0}\n", "agent", "loop.max_turns"),
    ("kind: agent\nname: a\ndescription: d\nprompt: p\nmodel: cheap\nloop: {forever: true}\n", "agent", "loop.forever"),
    ("kind: prompt\nname: Bad Name\ndescription: d\nbody: b\n", "prompt", "name"),
    ("kind: prompt\nname: p\ndescription: '  '\nbody: b\n", "prompt", "description"),
    ("kind: prompt\nname: p\ndescription: d\n", "prompt", "needs a body"),
    ("kind: prompt\nname: p\ndescription: d\nbody: b\nneeds: [shell]\n", "prompt", "<prefix>:<value>"),
    ("kind: prompt\nname: p\ndescription: d\nbody: b\nneeds: ['wish:x']\n", "prompt", "unknown prefix"),
    ("kind: prompt\nname: p\ndescription: d\nbody: b\nneeds: ['env:secret-value']\n", "prompt", "never values"),
    ("kind: prompt\nname: p\ndescription: d\nbody: b\ntypo_field: 1\n", "prompt", "typo_field"),
])
def test_invalid_shapes_fail_with_a_kind_aware_error(tmp_path, text, kind, needle):
    err = expect_error(tmp_path, "m.yaml", text)
    assert err.kind == kind
    assert needle in str(err), str(err)


def test_unknown_kind_is_an_error_on_the_kind_line(tmp_path):
    err = expect_error(tmp_path, "m.yaml", "name: x\nkind: workflow\ndescription: d\n")
    assert err.line == 2 and "kind must be one of" in err.message


def test_error_points_at_the_offending_frontmatter_line(tmp_path):
    err = expect_error(tmp_path, "p.md", "---\nkind: model\nname: m\ndescription: d\nfamily: f\n"
                                         "context_tokens: -5\n---\n")
    assert err.line == 6 and err.kind == "model"
    assert str(err).startswith(f"{tmp_path / 'p.md'}:6: [model] context_tokens")


def test_yaml_syntax_error_reports_its_line(tmp_path):
    err = expect_error(tmp_path, "p.md", "---\nkind: prompt\nname: [unclosed\n---\nbody\n")
    assert err.line is not None and err.line >= 3 and "YAML" in err.message


def test_markdown_without_frontmatter_is_an_error_when_named_directly(tmp_path):
    err = expect_error(tmp_path, "p.md", "just prose\n")
    assert err.line == 1 and "frontmatter" in err.message


# --- the crossover rule: prompts never execute, tools never prompt -------------

def test_executing_prompt_without_a_tool_in_needs_fails(tmp_path):
    err = expect_error(tmp_path, "p.md", "---\nkind: prompt\nname: p\ndescription: d\nexecutes: true\n"
                                         "needs: ['grant:Exec(git status)']\n---\nrun it\n")
    assert "prompts never execute" in err.message


def test_executing_prompt_naming_a_tool_or_connector_passes():
    PromptSpec(name="p", description="d", body="b", executes=True, needs=["tool:queue-snapshot"])
    PromptSpec(name="p", description="d", body="b", executes=True, needs=["connector:slack"])


@pytest.mark.parametrize("key", ["prompt: p", "body_ref: x.md", "variables: [a]", "model: cheap", "persona: v"])
@pytest.mark.parametrize("kind", ["tool", "connector"])
def test_tools_never_carry_prompt_fields(tmp_path, kind, key):
    text = (f"kind: {kind}\nname: t\ndescription: d\ntransport: remote\nentry: x\n"
            f"auth_scheme: oauth\n{key}\n")
    err = expect_error(tmp_path, "t.yaml", text)
    assert "tools never prompt" in err.message and err.kind == kind


def test_tool_needing_a_prompt_directly_fails_but_an_agent_passes():
    with pytest.raises(ValidationError, match="tools never prompt"):
        ToolSpec(name="t", description="d", transport="script", entry="x", needs=["prompt:judge"])
    ToolSpec(name="t", description="d", transport="script", entry="x", needs=["agent:judge"])


# --- lint --------------------------------------------------------------------

def test_lint_collects_every_error_and_duplicates(tmp_path):
    write(tmp_path, "a/tool.yaml", "kind: tool\nname: t\ndescription: d\ntransport: script\nentry: x\n")
    write(tmp_path, "b/tool.yaml", "kind: tool\nname: t\ndescription: d\ntransport: script\nentry: y\n")
    write(tmp_path, "bad.yaml", "kind: model\nname: m\ndescription: d\n")
    write(tmp_path, "notes.md", "# not a manifest\n")
    write(tmp_path, "other.yaml", "some: config\n")
    result = lint(tmp_path)
    assert not result.ok
    messages = [f.message for f in result.errors]
    assert len(messages) == 2
    assert any("duplicate tool 't'" in m for m in messages)
    assert any("family" in m for m in messages)


def test_lint_warns_on_an_unknown_harness_without_failing(tmp_path):
    write(tmp_path, "t.yaml", "kind: tool\nname: t\ndescription: d\ntransport: script\nentry: x\n"
                              "runs_on: [claude, cursor]\n")
    result = lint(tmp_path)
    assert result.ok
    assert [f.level for f in result.findings] == ["warning"]
    assert "cursor" in result.findings[0].message


def test_lint_missing_path_is_an_error(tmp_path):
    assert not lint(tmp_path / "nope").ok


def test_main_exit_codes_and_output(tmp_path):
    out = io.StringIO()
    assert specs.main(FIXTURES, out) == 0
    assert "9 valid manifest(s)" in out.getvalue() and "0 error(s)" in out.getvalue()
    bad = write(tmp_path, "m.yaml", "kind: model\nname: m\ndescription: d\n")
    out = io.StringIO()
    assert specs.main(bad, out) == 1
    assert f"{bad}:1: error: [model] family" in out.getvalue()


def test_agentflow_capabilities_lint_verb(tmp_path, capsys):
    assert cli.main(["capabilities", "lint", str(FIXTURES)]) == 0
    bad = write(tmp_path, "m.yaml", "kind: agent\nname: a\ndescription: d\nmodel: cheap\n")
    assert cli.main(["capabilities", "lint", str(bad)]) == 1
    assert "[agent] prompt" in capsys.readouterr().out


def test_front_door_agent_fields_validate_env_names_never_values():
    spec = AgentSpec(
        name="devin", description="d", prompt="p", model="strong",
        cli=["{cli}", "--model", "{model}"], env=["DEVIN_API_KEY", "DEVIN_API_KEY"],
        key_var="DEVIN_API_KEY", model_policy={"router": "devin-inventory"},
        skill="overseer-loop", lanes=["queue"], sandbox_profile="smart")
    assert spec.env == ["DEVIN_API_KEY"]
    for kwargs in ({"env": ["DEVIN_API_KEY=secret"]}, {"key_var": "secret-value"}):
        try:
            AgentSpec(name="bad", description="d", prompt="p", model="cheap", **kwargs)
            raise AssertionError("credential-looking front-door fields must refuse values")
        except ValueError as exc:
            assert "env var NAME" in str(exc)
