"""Dispatch by agent type: `Agent type` / `Persona` rows, composed through the catalog at launch,
holding (never killing) when they cannot run, and every run stamped with its own agent id."""

import json
from pathlib import Path
from unittest.mock import MagicMock

from directive_queue_mcp import agent_types, ids, runner, service, store
from directive_queue_mcp import queue_block as qb
from tests_queue.test_service import add_directive, run_git, ws  # noqa: F401  (fixture)

HARNESS = Path(service.__file__).resolve().parents[3]


def test_the_rows_parse_render_and_ride_through_a_status_change():
    state = qb.QueueState("Queued", "claude", agent_type="reviewer", persona="claude-cloud")
    text = "# X\n\n" + qb.render(state) + "\n"
    assert "| Agent type | reviewer |" in text and "| Persona | claude-cloud |" in text
    back = qb.parse(text)
    assert (back.agent_type, back.persona) == ("reviewer", "claude-cloud")
    moved = qb.parse(qb.apply(text, "Approved", "robert-claude", now="2026-09-24 16:00"))
    assert (moved.status, moved.agent_type, moved.persona) == ("Approved", "reviewer", "claude-cloud")
    assert "Agent type" not in qb.render(qb.QueueState("Queued", "claude"))   # absent stays absent


def test_no_row_degrades_to_a_plain_dispatch_when_the_catalog_cannot_help():
    boom = lambda project: 1 / 0                                            # noqa: E731
    got = agent_types.compose("claude", None, None, HARNESS, load=boom)     # catalog fails
    assert (got.type, got.explicit, got.preamble, got.hold) == ("builder", False, "", None)
    assert agent_types.compose("tobor", None, None, HARNESS, load=boom).type is None


def test_no_row_attaches_the_types_declared_persona():
    got = agent_types.compose("devin", None, None, HARNESS)
    assert (got.type, got.explicit, got.hold) == ("builder", False, None)
    assert got.persona == "steady-builder"
    assert got.preamble.startswith("## Persona: steady-builder\n\n") and got.preamble.endswith("---\n\n")
    assert "## Agent type" not in got.preamble      # the type prompt stays explicit-only


def test_an_explicit_type_resolves_to_its_prompt_and_declared_persona():
    got = agent_types.compose("claude", "reviewer", None, HARNESS, env_names=set())
    assert got.hold is None and got.output == "review_json"
    assert got.persona == "change-reviewer"
    assert got.preamble.startswith("## Agent type: reviewer\n\nPre-review branch {branch}")
    assert "What you hand back: review_json." in got.preamble and got.preamble.endswith("---\n\n")
    assert "\n## Persona: change-reviewer\n" in got.preamble


def test_an_explicit_persona_overrides_the_type_default_and_none_opts_out():
    got = agent_types.compose("claude", "reviewer", "steady-builder", HARNESS, env_names=set())
    assert got.hold is None and got.persona == "steady-builder"
    assert "## Persona: steady-builder" in got.preamble
    assert "## Persona: change-reviewer" not in got.preamble

    bare = agent_types.compose("claude", "reviewer", "none", HARNESS, env_names=set())
    assert bare.hold is None and bare.persona is None
    assert bare.preamble.startswith("## Agent type: reviewer")
    assert "## Persona:" not in bare.preamble


def test_the_overseer_type_carries_the_overseer_persona():
    got = agent_types.compose("devin", "overseer", None, HARNESS, env_names=set())
    assert got.hold is None and got.persona == "overseer"
    assert "\n## Persona: overseer\n" in got.preamble


def test_what_cannot_run_is_a_hold_that_names_why():
    cases = [("claude", "checker", None, "is a command"),
             ("claude", "no-such-type", None, "no agent type 'no-such-type'"),
             ("claude", "reviewer", "nobody-here", "no persona 'nobody-here'"),
             ("tobor", None, "claude-cloud", "runs no agent type")]
    for agent, kind, persona, why in cases:
        got = agent_types.compose(agent, kind, persona, HARNESS, env_names=set())
        assert got.hold and why in got.hold, (kind, got.hold)
    broken = agent_types.compose("claude", "reviewer", None, HARNESS,
                                 load=lambda p: (_ for _ in ()).throw(ImportError("gone")))
    assert "catalog is unavailable" in broken.hold


def _with_rows(path, **rows):
    text = path.read_text(encoding="utf-8")
    extra = "".join(f"| {k} | {v} |\n" for k, v in rows.items())
    path.write_text(text.replace("| Base branch | - |\n", "| Base branch | - |\n" + extra),
                    encoding="utf-8")
    repo = path.parents[2]
    run_git(repo, "commit", "-qam", "rows")
    run_git(repo, "push", "-q", "origin", "main")


def test_a_dispatch_is_typed_and_stamped_with_its_own_agent_id(ws, tmp_path, monkeypatch):  # noqa: F811
    repo, _ = ws
    path = add_directive(repo, "Queued", "claude")
    _with_rows(path, **{"Agent type": "reviewer"})
    seen = {}
    monkeypatch.setattr(runner, "launch", lambda cmd, cwd, log, **kw:
                        seen.update(cmd=cmd, **kw) or MagicMock(pid=999, poll=lambda: None))
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    prompt = seen["cmd"][seen["cmd"].index("-p") + 1]
    assert prompt.startswith("## Agent type: reviewer")
    assert "\n## Persona: change-reviewer\n" in prompt
    env = seen["extra_env"]
    assert env[agent_types.COMPOSED_PREAMBLE_ENV].startswith("## Agent type: reviewer")
    assert ids.ULID_RE.match(env[ids.ENV_ID]) and env[ids.ENV_WORK] == "DemoRepo/Phase_1_Directive.md"
    assert env[ids.ENV_ACTOR] == "claude"
    run = runner.last_runs()[("demorepo", "phase_1_directive.md")]
    assert (run["agent_id"], run["type"]) == (env[ids.ENV_ID], "reviewer")
    spawned = ids.registry(tmp_path)[env[ids.ENV_ID]]
    assert (spawned["kind"], spawned["work_id"]) == ("reviewer", "DemoRepo/Phase_1_Directive.md")
    # the type stamp rides the claim note; launched is the second write (Dispatch_Atomic)
    assert any("type=reviewer as change-reviewer" in e
               for e in store.read_state(path).log)


def test_a_persona_none_row_dispatches_the_type_without_a_persona(ws, monkeypatch):  # noqa: F811
    repo, _ = ws
    path = add_directive(repo, "Queued", "claude")
    _with_rows(path, **{"Agent type": "reviewer", "Persona": "none"})
    seen = {}
    monkeypatch.setattr(runner, "launch", lambda cmd, cwd, log, **kw:
                        seen.update(cmd=cmd, **kw) or MagicMock(pid=999, poll=lambda: None))
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress", out
    prompt = seen["cmd"][seen["cmd"].index("-p") + 1]
    assert prompt.startswith("## Agent type: reviewer")
    assert "## Persona:" not in prompt
    log = store.read_state(path).log
    assert any("type=reviewer" in e for e in log)
    assert all("as none" not in e for e in log)


def test_an_untyped_dispatch_is_recorded_as_builder_with_its_default_persona(ws, tmp_path, monkeypatch):  # noqa: F811
    repo, _ = ws
    add_directive(repo, "Queued", "claude")
    seen = {}
    monkeypatch.setattr(runner, "launch", lambda cmd, cwd, log, **kw:
                        seen.update(cmd=cmd, **kw) or MagicMock(pid=999, poll=lambda: None))
    service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    prompt = seen["cmd"][seen["cmd"].index("-p") + 1]
    assert not prompt.startswith("## Agent type")
    assert prompt.startswith("## Persona: steady-builder")
    run = runner.last_runs()[("demorepo", "phase_1_directive.md")]
    assert run["type"] == "builder" and ids.ULID_RE.match(run["agent_id"])


def test_an_unrunnable_type_holds_and_keeps_the_status(ws, tmp_path, monkeypatch):  # noqa: F811
    repo, _ = ws
    path = add_directive(repo, "Queued", "claude")
    _with_rows(path, **{"Agent type": "checker"})
    launched = []
    monkeypatch.setattr(runner, "launch", lambda *a, **k: launched.append(a))
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "Approved" and "is a command" in out["error"] and launched == []


def test_verifier_composition_reaches_every_text_provider_with_the_same_shape():
    prompts = []
    for provider in ("claude", "devin", "aider", "antigravity", "opencode"):
        got = agent_types.compose(provider, "verifier", None, HARNESS, env_names=set())
        assert got.hold is None, (provider, got.hold)
        assert got.persona == "verifier"
        assert got.preamble.startswith("## Agent type: verifier\n\n")
        assert "\n## Persona: verifier\n" in got.preamble
        prompts.append(got.preamble)
    assert len(set(prompts)) == 1


def test_every_new_job_persona_composes_identically_on_each_declared_provider():
    providers = ("claude", "devin", "aider", "antigravity", "opencode")
    for persona in ("verifier", "researcher", "merge-sweeper", "janitor-triage", "summarizer"):
        preambles = []
        for provider in providers:
            got = agent_types.compose(provider, "reviewer", persona, HARNESS, env_names=set())
            assert got.hold is None, (persona, provider, got.hold)
            preambles.append(got.preamble)
        assert len(set(preambles)) == 1, persona
        assert f"\n## Persona: {persona}\n" in preambles[0]


def test_a_type_or_persona_outside_the_provider_is_a_hold():
    got = agent_types.compose("opencode", "overseer", None, HARNESS, env_names=set())
    assert got.hold and "does not run on opencode" in got.hold
    got = agent_types.compose("claude", "reviewer", "overseer-chat", HARNESS, env_names=set())
    # overseer-chat runs on claude, so this resolves; use an agentflow-only persona instead.
    assert got.hold is None
    got = agent_types.compose("opencode", "reviewer", "terse-advisor", HARNESS, env_names=set())
    assert got.hold and "persona terse-advisor does not run on opencode" in got.hold
