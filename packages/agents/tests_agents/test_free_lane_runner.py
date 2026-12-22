"""The free lane's native adapter on the runner path: a `model: free`
definition with `[free] providers` resolves the agentflow_free client
through agentflow_loop.free_persona_call - before the harness branch, so it
works even with `[agents] harness = "devin"`. With no providers the lane
fails closed exactly as before."""

from types import SimpleNamespace

import pytest

from agentflow_agents import registry, runner
from agentflow_agents.runner import RunnerError
from agentflow_loop import free_persona_call


def _def(tmp_path, lane, command=""):
    return registry.Definition(name="x", model_lane=lane, identity="x.md",
                               output="markdown_note", max_minutes=5,
                               defs_dir=tmp_path, command=command)


def test_a_free_definition_with_providers_runs_the_native_adapter(tmp_path, monkeypatch):
    calls = []

    def fake_ask(lane_cfg, prompt, **kw):
        calls.append((lane_cfg, prompt, kw))
        return True, "the verdict", {"provider": "groq"}

    monkeypatch.setattr(free_persona_call.client, "ask", fake_ask)
    settings = SimpleNamespace(
        agents={"harness": "devin"},           # the native lane wins before the harness
        free={"providers": ["groq"]}, secrets_file=None,
        state_dir=tmp_path / "state")
    call = runner.call_model_for(settings, _def(tmp_path, "free"))
    assert call("the prompt") == "the verdict"
    [(lane_cfg, prompt, kw)] = calls
    assert lane_cfg == {"providers": ["groq"]}
    assert prompt and kw["kind"] == "x"        # the definition's own name


def test_a_free_definition_without_providers_behaves_as_before(tmp_path):
    """No `[free] providers`: the old fail-closed lane resolution, exactly as
    before - an unconfigured free lane refuses."""
    settings = SimpleNamespace(agents={}, free={})
    with pytest.raises(RunnerError, match="disabled"):
        runner.call_model_for(settings, _def(tmp_path, "free"))


def test_a_free_definition_with_no_free_table_behaves_as_before(tmp_path):
    """No `[free]` table at all: unchanged - the free_pools mark path."""
    settings = SimpleNamespace(agents={"free": "sonnet"}, claude_cli="claude")
    with pytest.raises(RunnerError, match="free_pools"):
        runner.call_model_for(settings, _def(tmp_path, "free"))


# --- the free_pools spec path scrubs at the spec_call sink ---------------------

TOKEN = "sk-" + "aB3xY7" * 4


def _argv_sink(monkeypatch):
    """Fake the claude binary: capture the argv `claude -p` was launched with."""
    ran = {}

    def fake_run(argv, **kw):
        ran["argv"] = argv
        return SimpleNamespace(stdout='{"result": "ok", "session_id": "s"}',
                               stderr="", returncode=0)

    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    monkeypatch.setattr(runner.shutil, "which", lambda c: c)
    return ran


def test_the_free_lane_spec_path_scrubs_the_prompt_at_the_sink(tmp_path, monkeypatch):
    """model_lane `free` without [free].providers resolves an [agents]
    free_pools spec into `claude -p` - a path that never crosses client.ask.
    The egress scrub lives inside spec_call itself, so the specialist's
    log-tail text is masked no matter which call site reached the sink."""
    ran = _argv_sink(monkeypatch)
    settings = SimpleNamespace(
        agents={"free": "openrouter/x:free", "free_pools": ["openrouter/x:free"]},
        claude_cli="claude", secrets_file=None)
    call = runner.call_model_for(settings, _def(tmp_path, "free"))
    assert call(f"log tail: the key {TOKEN} ended the run") == "ok"
    sent = ran["argv"][ran["argv"].index("-p") + 1]
    assert TOKEN not in sent and "[redacted]" in sent


def test_spec_call_scrubs_a_free_pool_spec_for_any_caller(tmp_path, monkeypatch):
    """The sink itself, not the call site: a caller that reaches spec_call
    directly (the compat probe does) gets the same scrub."""
    ran = _argv_sink(monkeypatch)
    settings = SimpleNamespace(agents={"free_pools": ["openrouter/x:free"]},
                               claude_cli="claude", secrets_file=None)
    call = runner.spec_call(settings, "openrouter/x:free", timeout_s=60)
    assert call(f"probe with {TOKEN} inside") == "ok"
    sent = ran["argv"][ran["argv"].index("-p") + 1]
    assert TOKEN not in sent and "[redacted]" in sent


def test_spec_call_leaves_a_non_free_spec_alone(tmp_path, monkeypatch):
    """The scrub is the free-pool guard: a spec outside [agents] free_pools
    passes its prompt through untouched."""
    ran = _argv_sink(monkeypatch)
    settings = SimpleNamespace(agents={"free_pools": ["openrouter/x:free"]},
                               claude_cli="claude", secrets_file=None)
    call = runner.spec_call(settings, "sonnet", timeout_s=60)
    assert call(f"probe with {TOKEN} inside") == "ok"
    sent = ran["argv"][ran["argv"].index("-p") + 1]
    assert TOKEN in sent
