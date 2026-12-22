"""Lane/job persona coverage: catalog bindings, composition and inventory."""

from pathlib import Path

from agentflow_loop import lane_personas
from agentflow_loop.config import REPO_ROOT


def _catalog():
    from agentflow_agents import catalog
    return catalog, catalog.scan(catalog.default_roots(None, Path(REPO_ROOT), None))


def test_required_job_personas_exist_and_agent_types_bind_them():
    _catalog_mod, cat = _catalog()
    for name in ("verifier", "researcher", "merge-sweeper", "janitor-triage", "summarizer"):
        hit = cat.canonical("persona", name)
        assert hit is not None, name
        assert hit.spec.body.strip(), name
    bindings = {
        "verifier": "verifier",
        "research": "researcher",
        "summarizer": "summarizer",
        "reviewer": "change-reviewer",
    }
    for agent_type, persona in bindings.items():
        hit = cat.canonical("agent", agent_type)
        assert hit is not None and hit.spec.persona == persona


def test_defs_root_role_contracts_stay_bound_to_their_agent_types():
    _catalog_mod, cat = _catalog()
    for agent_type, prompt in (("verifier", "verifier-identity"),
                               ("research", "research-identity"),
                               ("summarizer", "summarizer-identity")):
        hit = cat.canonical("agent", agent_type)
        assert hit is not None and hit.spec.prompt == prompt
        assert cat.canonical("prompt", prompt) is not None


def test_specialist_composition_stamps_type_and_persona():
    text = lane_personas.compose_specialist("verify", "Evidence follows.", Path(REPO_ROOT))
    assert text.startswith("## Agent type: verifier\n\n")
    assert "\n## Persona: verifier\n" in text
    assert text.endswith("Evidence follows.")
    custom = lane_personas.compose_specialist("custom-kind", "plain", Path(REPO_ROOT))
    assert custom == "plain"


def test_overseer_driver_uses_the_same_composition_helper():
    text = lane_personas.compose_job("devin", "overseer", "overseer", "beat", Path(REPO_ROOT))
    assert text.startswith("## Agent type: overseer\n\n")
    assert "\n## Persona: overseer\n" in text
    assert text.endswith("beat")


def test_cloud_composition_matches_dispatch_for_build_and_review():
    from agentflow_loop.cloud_agents import dispatch_launch
    build, why = dispatch_launch._composed_persona()
    assert why is None and build is not None
    assert build.startswith("## Persona: steady-builder\n\n")
    assert "## Agent type:" not in build
    review, why = dispatch_launch._composed_persona(default_type="reviewer")
    assert why is None and review is not None
    assert review.startswith("## Agent type: reviewer\n\n")
    assert "\n## Persona: change-reviewer\n" in review


def test_opencode_run_composes_the_builder_stamp_before_launch(tmp_path, monkeypatch):
    from agentflow_loop import opencode_agent
    from agentflow_loop.cli_commands import opencode
    prompt_file = tmp_path / "prompt.md"
    prompt_file.write_text("do the task", encoding="utf-8")
    seen = {}
    monkeypatch.setattr(opencode, "load_settings", lambda: object())
    monkeypatch.setattr(
        opencode_agent, "run",
        lambda settings, repo, worktree, prompt, model=None:
        seen.update(prompt=prompt) or type("Result", (), {
            "ok": True, "reason": "ok", "seconds": 0.0,
            "percent_before": None, "percent_after": None,
            "output_path": None})())
    from types import SimpleNamespace
    args = SimpleNamespace(prompt_file=str(prompt_file), worktree=str(tmp_path),
                           model=None, agent_type="builder", persona=None,
                           opencode_cmd="run")
    assert opencode.dispatch(args) == 0
    assert seen["prompt"].startswith("## Agent type: builder\n\n")
    assert "\n## Persona: steady-builder\n" in seen["prompt"]
    assert seen["prompt"].endswith("do the task")


def test_inventory_covers_every_agent_type_without_reach_warnings():
    _catalog_mod, cat = _catalog()
    inv = lane_personas.inventory(cat)
    assert inv["uncovered_types"] == []
    assert inv["missing_personas"] == []
    assert inv["reach_warnings"] == []
    assert inv["type_persona_drift"] == []
    lanes = {(row.lane, row.job): row for row in inv["lanes"]}
    assert lanes[("specialists", "evidence verify")].persona == "verifier"
    assert lanes[("merge sweep", "merge-when-green")].persona == "merge-sweeper"
    assert lanes[("janitor", "cleanup triage")].persona == "janitor-triage"


def test_inventory_skips_front_door_provider_kinds_but_flags_roster_types():
    catalog_mod, cat = _catalog()
    from agentflow_agents import front_door, specs
    provider_kinds = front_door.known_names(cat)
    assert {"claude", "devin"} <= set(provider_kinds)
    orphan = specs.AgentSpec.model_validate({
        "kind": "agent", "name": "orphan-roster-type", "description": "no lane owns this",
        "prompt": "overseer-triage", "model": "strong"})
    synthetic = catalog_mod.Catalog(
        entries=[*cat.entries, catalog_mod.Entry(orphan, Path("orphan.yaml"), "project")])
    uncovered = lane_personas.inventory(synthetic)["uncovered_types"]
    assert uncovered == ["orphan-roster-type"]
    assert not set(provider_kinds) & set(uncovered)
