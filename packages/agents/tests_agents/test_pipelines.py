"""Pipelines (Pipeline_Spec): workflows as steps of agent types, checked against the catalog."""

import io
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from agentflow_agents import catalog, pipelines, specs

REPO = Path(__file__).resolve().parents[3]


def scan(tmp_path, extra: dict[str, str] | None = None):
    eco = tmp_path / "Agents"
    eco.mkdir(exist_ok=True)
    for name, body in (extra or {}).items():
        (eco / f"{name}.yaml").write_text(body, encoding="utf-8")
    roots = catalog.default_roots(tmp_path / "home", REPO, tmp_path)
    return catalog.scan(roots)


def pipe(steps: str, name="p") -> str:
    return f"kind: pipeline\nname: {name}\ndescription: test\nsteps:\n{steps}"


def test_the_five_shipped_workflows_load_and_check_clean(tmp_path):
    cat = scan(tmp_path)
    names = [p.name for p in pipelines.pipelines(cat)]
    assert names == ["dead-run", "directive", "merge-sweep", "overseer-beat", "specialist-lane"]
    problems = [pr for p in pipelines.pipelines(cat) for pr in pipelines.check(p, cat)]
    assert [pr for pr in problems if not pr.warning] == []


@pytest.mark.parametrize("steps,why", [
    ("  - {id: a, type: nope}\n", "no agent type 'nope'"),
    ("  - {id: a, type: builder}\n  - {id: b, type: builder, checks: a}\n", "builder is not checker"),
    ("  - {id: a, type: builder, persona: x}\n  - {id: b, type: checker, persona: x, checks: a}\n",
     "no persona 'x'"),
    ("  - {id: a, type: checker, checks: b}\n  - {id: b, type: builder}\n", "comes after it"),
    ("  - {id: a, type: builder}\n  - {id: b, type: checker, takes: review_json}\n",
     "hands back 'branch_pushed'"),
    ("  - {id: a, type: checker, takes: branch_pushed}\n", "no agent step before it"),
    ("  - {id: a, type: builder, on_fail: 'back:b'}\n  - {id: b, type: checker}\n", "earlier step"),
    ("  - {id: a, type: builder}\n  - {id: b, type: checker, checks: z}\n", "not a step here"),
])
def test_each_rule_refuses_its_pipeline(tmp_path, steps, why):
    cat = scan(tmp_path, {"p": pipe(steps)})
    (p,) = [x for x in pipelines.pipelines(cat) if x.name == "p"]
    errors = [str(pr) for pr in pipelines.check(p, cat) if not pr.warning]
    assert any(why in e for e in errors), errors


def test_the_same_persona_on_both_sides_is_refused_even_across_types(tmp_path):
    persona = ("kind: persona\nname: robert-claude\ndescription: d\nactor: robert-claude\n"
               "body: \"the laptop's Claude\"\n")
    (tmp_path / "Agents").mkdir()
    (tmp_path / "Agents" / "persona.yaml").write_text(persona, encoding="utf-8")
    cat = scan(tmp_path, {"p": pipe("  - {id: a, type: builder, persona: robert-claude}\n"
                                    "  - {id: b, type: reviewer, persona: robert-claude, checks: a}\n")})
    (p,) = [x for x in pipelines.pipelines(cat) if x.name == "p"]
    assert any("same persona" in str(pr) for pr in pipelines.check(p, cat))


def test_persona_none_is_an_explicit_opt_out(tmp_path):
    cat = scan(tmp_path, {"p": pipe("  - {id: a, type: builder, persona: none}\n"
                                    "  - {id: b, type: checker, persona: none, checks: a}\n")})
    (p,) = [x for x in pipelines.pipelines(cat) if x.name == "p"]
    assert pipelines.check(p, cat) == []
    assert " as none" not in pipelines.render(p, cat)


def test_a_model_checker_is_a_warning_not_an_error(tmp_path):
    cat = scan(tmp_path, {"p": pipe("  - {id: a, type: builder}\n  - {id: b, type: reviewer, checks: a}\n")})
    (p,) = [x for x in pipelines.pipelines(cat) if x.name == "p"]
    (pr,) = pipelines.check(p, cat)
    assert pr.warning and "deterministic check is preferred" in pr.message


@pytest.mark.parametrize("step", [
    {"id": "a"},                                              # neither type nor human
    {"id": "a", "type": "builder", "human": True},            # both
    {"id": "a", "type": "builder", "gate": "vibes"},          # not an existing gate
    {"id": "a", "type": "builder", "on_fail": "retry"},       # not '' / hold / back:<id>
])
def test_the_schema_refuses_malformed_steps(step):
    with pytest.raises(ValidationError):
        specs.PipelineSpec(name="p", description="d", steps=[step])


def test_step_ids_are_unique():
    with pytest.raises(ValidationError, match="used twice"):
        specs.PipelineSpec(name="p", description="d",
                           steps=[{"id": "a", "type": "builder"}, {"id": "a", "human": True}])


def test_show_reads_as_plain_language_and_check_exits_by_errors(tmp_path):
    cat = scan(tmp_path, {"bad": pipe("  - {id: a, type: nope}\n", name="bad")})
    out = io.StringIO()
    assert pipelines.main(SimpleNamespace(pipeline_cmd="show", name="directive", project=REPO), cat, out) == 0
    text = out.getvalue()
    assert "1. build: builder (strong, hands back branch_pushed); waits for approved" in text
    assert "checks build; takes branch_pushed; on failure goes back to build" in text
    assert "4. merge: a person" in text
    out = io.StringIO()
    assert pipelines.main(SimpleNamespace(pipeline_cmd="check", name="bad", project=REPO), cat, out) == 1
    assert "bad/a: error: no agent type 'nope'" in out.getvalue()
    assert pipelines.main(SimpleNamespace(pipeline_cmd="check", name="directive", project=REPO),
                          cat, io.StringIO()) == 0
    out = io.StringIO()
    assert pipelines.main(SimpleNamespace(pipeline_cmd="show", name="nosuch", project=REPO), cat, out) == 1
    assert "known: " in out.getvalue()
