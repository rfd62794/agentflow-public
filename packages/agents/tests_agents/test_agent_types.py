"""Agent types (Agent_Types_Unify): one catalog AgentSpec per kind of agent, the roster read
through it, and every type composing and preflighting from the shipped manifests."""

from pathlib import Path

import pytest

from agentflow_agents import catalog, registry, specs

REPO = Path(__file__).resolve().parents[3]
TYPES = ("builder", "checker", "reviewer", "summarizer", "research", "overseer", "queue_snapshot",
         "verifier")


@pytest.fixture(scope="module")
def cat(tmp_path_factory):
    home = tmp_path_factory.mktemp("home")                 # no machine skills leak in
    return catalog.scan(catalog.default_roots(home, REPO, None))


@pytest.mark.parametrize("name", TYPES)
def test_every_shipped_type_composes_and_preflights(cat, name):
    entry = cat.canonical("agent", name)
    assert entry is not None, f"no agent manifest {name}"
    got = catalog.resolve(entry.spec, cat)
    assert got.missing == () and got.prompt_text.strip()
    assert catalog.preflight(got.parts, cat).ok
    assert entry.spec.output in specs.OUTPUTS


def test_the_catalog_has_no_failures_or_duplicates_from_the_shipped_manifests(cat):
    shipped = [f for f in cat.failures if "agentflow_agents" in str(f.path) or "prompt_defs" in str(f.path)]
    assert shipped == [] and cat.dupes() == []


def test_the_shipped_profiles_and_shims_do_not_drift(cat):
    """`agentflow capabilities drift` over this checkout's real catalog: every
    .devin/agents profile and pointer shim still matches its manifest (the
    drift check itself is name/description equality to the pointed file -
    test_catalog owns its rules; this row keeps the shipped set in sync)."""
    assert cat.drift() == []


@pytest.mark.parametrize("name,lane,identity,output,minutes,command", [
    ("summarizer", "cheap", "summarizer.md", "markdown_note", 5, ""),
    ("research", "cheap", "research.md", "markdown_note", 5, ""),
    ("verifier", "cheap", "verifier.md", "verifier_json", 5, ""),
    ("queue_snapshot", "deterministic", "queue_snapshot.md", "markdown_note", 1,
     "uv run --no-project python packages/agents/agentflow_agents/queue_snapshot.py"),
])
def test_the_roster_reads_exactly_what_its_toml_rows_said(name, lane, identity, output, minutes, command):
    d = registry.load(name)
    assert (d.model_lane, d.identity, d.output, d.max_minutes, d.command) == \
        (lane, identity, output, minutes, command)
    assert d.identity_path == registry.DEFS_DIR / identity


def test_catalog_types_are_not_roster_specialists():
    names = registry.roster_names()
    assert set(names) == {"summarizer", "research", "verifier", "queue_snapshot"}
    with pytest.raises(registry.RegistryError, match="not a roster contract"):
        registry.load("builder")


def test_an_agent_output_is_a_closed_vocabulary_and_command_follows_the_lane():
    base = dict(name="x", description="d", prompt="p")
    assert specs.AgentSpec(**base, model="cheap", output="review_json").output == "review_json"
    with pytest.raises(ValueError):
        specs.AgentSpec(**base, model="cheap", output="whatever")
    with pytest.raises(ValueError, match="needs a command"):
        specs.AgentSpec(**base, model="deterministic")
    with pytest.raises(ValueError, match="only meaningful"):
        specs.AgentSpec(**base, model="cheap", command="echo hi")


def test_every_model_bearing_type_accepts_devin(cat):
    """Devin_All_Pipeline_Roles (Robert 2026-09-30): "devin needs to be able to
    be assigned Agent for ALL Steps, including Claude Steps" - every type with
    a model lane composes for devin; deterministic script steps stay
    runs_on [agentflow] and are never model-backed."""
    for name in ("builder", "reviewer", "verifier", "summarizer", "research", "overseer"):
        entry = cat.canonical("agent", name)
        assert entry is not None, f"no agent manifest {name}"
        assert "devin" in entry.spec.runs_on, f"{name} is not devin-resolvable"
    for name in ("checker", "queue_snapshot"):
        entry = cat.canonical("agent", name)
        assert entry is not None, f"no agent manifest {name}"
        assert entry.spec.model == "deterministic"
        assert entry.spec.runs_on == ["agentflow"]


def test_the_overseer_persona_loads_from_the_catalog(cat):
    """Persona_Refresh_Directive (2026-09-27): overseer's standing authority now includes a
    bounded merge/Done path (verified-green, non-protected, non-visual, pinned to the verified
    head; the queue's mark_done gate still enforces the merged check) - it no longer blankly
    says "never mark Done, never merge"."""
    entry = cat.canonical("persona", "overseer")
    assert entry is not None, "defs/personas/overseer.md did not load"
    spec = entry.spec
    assert spec.actor == "devin"
    assert set(spec.runs_on) >= {"devin", "claude"}
    assert "verified-green" in spec.charter and "mark_done gate" in spec.charter
    assert "protected repos" in spec.charter and "escalate" in spec.charter
    assert spec.body.strip()


def test_the_conflict_resolver_persona_loads_from_the_catalog(cat):
    entry = cat.canonical("persona", "conflict-resolver")
    assert entry is not None, "defs/personas/conflict-resolver.md did not load"
    spec = entry.spec
    assert set(spec.runs_on) >= {"devin", "claude"}
    assert "add-only" in spec.charter and "comment-only" in spec.charter
    assert "escalate" in spec.charter
    assert spec.body.strip()


def test_the_overseer_chat_persona_loads_from_the_catalog(cat):
    entry = cat.canonical("persona", "overseer-chat")
    assert entry is not None, "defs/personas/overseer-chat.md did not load"
    spec = entry.spec
    assert set(spec.runs_on) >= {"devin", "claude"}
    assert "mark_done gate" in spec.charter and "protected repos" in spec.charter
    assert spec.body.strip()


def test_the_repo_manager_persona_loads_from_the_catalog(cat):
    entry = cat.canonical("persona", "repo-manager")
    assert entry is not None, "defs/personas/repo-manager.md did not load"
    spec = entry.spec
    assert spec.actor == "devin"
    assert set(spec.runs_on) >= {"devin", "claude"}
    assert "oversee one repo" in spec.charter and "sub-agents" in spec.charter
    assert "builder is never the verifier" in spec.charter
    assert "leftover" in spec.charter and "never deploy" in spec.charter
    assert "SOLID" in spec.charter and "KISS" in spec.charter
    assert "DIRECTION.md" in spec.body and "ROADMAP.md" in spec.body
    assert "<agent>-<device>-repoman" in spec.body and "[repoman:<repo>]" in spec.body \
        and "Never use kind `verdict`" in spec.body
    assert spec.body.strip()


def test_the_repo_manager_works_the_planning_chain_and_hands_off_only_leftovers(cat):
    body = cat.canonical("persona", "repo-manager").spec.body
    assert "Direction -> Roadmap -> Milestone -> Phase Directive -> Task -> Step" in body
    stop = body.split("## When you stop", 1)[1].split("## Talking to the Overseer", 1)[0]
    assert "Checkpoint" in stop and "canonical remote" in stop
    assert "Leftover handoff" in stop and "Draft or Queued" in stop
    assert "Final report" in stop
    assert "The shared backlog is not your work path" in body
    # PR #894's standing rule rides along in the rework.
    assert "## Harness feedback - standing rule" in body
    assert "Never silently\nwork around broken machinery" in body.replace("\r\n", "\n")


def test_the_repo_manager_skill_and_checklist_carry_the_same_loop():
    skill = (REPO / ".devin" / "skills" / "repo-manager" / "SKILL.md").read_text(encoding="utf-8")
    prompt = (REPO / "docs" / "repo_manager_prompt.md").read_text(encoding="utf-8")
    for text in (skill, prompt):
        assert "Direction -> Roadmap -> Milestone -> Phase Directive" in text or \
            "Phase Directive" in text
        assert "Leftover handoff" in text and "Checkpoint" in text
        assert "claim-draft" in text
    assert "orient, pick, delegate, verify, record, report" in prompt


def test_a_manifest_roster_entry_with_a_bad_prompt_fails_at_load(tmp_path):
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "x.yaml").write_text(
        "kind: agent\nname: x\ndescription: d\nprompt: nope\nmodel: cheap\noutput: markdown_note\n",
        encoding="utf-8")
    with pytest.raises(registry.RegistryError, match="prompt 'nope'"):
        registry.load("x", defs_dir=tmp_path)
