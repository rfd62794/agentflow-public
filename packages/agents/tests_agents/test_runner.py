import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_agents import registry, runner
from agentflow_agents.runner import RunnerError


def _def(tmp_path, lane, command=""):
    return registry.Definition(name="x", model_lane=lane, identity="x.md",
                               output="markdown_note", max_minutes=5,
                               defs_dir=tmp_path, command=command)


# --- run(): identity + task into one call, contract out -------------------------------


def test_run_sends_identity_and_task_in_one_prompt():
    seen = {}
    d = registry.load("summarizer")

    def fake(prompt):
        seen["prompt"] = prompt
        return "  the run died editing foo.py  "

    out = runner.run(d, "LOG TAIL HERE", call_model=fake)
    assert out == "the run died editing foo.py"          # markdown_note = stripped text
    assert "summarizer" in seen["prompt"]                # the identity was rendered
    assert "LOG TAIL HERE" in seen["prompt"]             # and the task followed it
    assert seen["prompt"].index("---") > 0               # one prompt: identity, then task


def test_an_empty_answer_breaks_the_markdown_note_contract():
    d = registry.load("summarizer")
    with pytest.raises(RunnerError, match="empty"):
        runner.run(d, "task", call_model=lambda prompt: "   ")


def test_the_shipped_research_produces_a_markdown_note():
    d = registry.load("research")
    answer = "[as-of 2026-09] uv is at 0.9.x\n[unverified] next release date\nCheck: pypi.org/project/uv"
    out = runner.run(d, "What is the latest uv version?", call_model=lambda p: answer)
    assert out == answer.strip()
    assert d.output == "markdown_note"


def test_no_tool_surface_exists_on_the_run_path():
    """The contract is text in, text out: run() accepts only a prompt->text
    callable and returns a string — there is nothing that could reach a tool."""
    d = registry.load("summarizer")
    calls = []

    def fake(prompt):
        calls.append(prompt)
        return "a note"

    assert runner.run(d, "t", call_model=fake) == "a note"
    assert len(calls) == 1 and isinstance(calls[0], str)


# --- verifier_json: {verdict, explanation, issues[]} enforced ----------------------------


def test_verifier_json_pass_renders_the_verdict_note():
    d = registry.load("verifier")

    def fake(prompt):
        return '{"verdict": "PASS", "explanation": "every claim supported", "issues": []}'

    out = runner.run(d, "report + log", call_model=fake)
    assert out == "PASS\n\nevery claim supported"


def test_verifier_json_flag_lists_each_unsupported_claim():
    d = registry.load("verifier")

    def fake(prompt):
        return ('{"verdict": "FLAG", "explanation": "counts do not match", '
                '"issues": ["claims 42 tests, log shows 9", "no commit in log"]}')

    out = runner.run(d, "report + log", call_model=fake)
    assert out.startswith("FLAG")
    assert "counts do not match" in out
    assert "- claims 42 tests, log shows 9" in out
    assert "- no commit in log" in out


def test_verifier_json_accepts_prose_or_a_fence_around_the_object():
    d = registry.load("verifier")
    fenced = ('Here is my verdict.\n```json\n'
              '{"verdict": "flag", "explanation": "one miss", "issues": ["x"]}\n```')
    out = runner.run(d, "t", call_model=lambda prompt: fenced)
    assert out.startswith("FLAG")           # verdict normalized to upper case


def test_verifier_json_rejects_an_answer_without_an_object():
    d = registry.load("verifier")
    with pytest.raises(RunnerError, match="no JSON object"):
        runner.run(d, "t", call_model=lambda prompt: "PASS, everything looks fine")


def test_verifier_json_rejects_a_verdict_outside_pass_flag():
    d = registry.load("verifier")
    bad = '{"verdict": "MAYBE", "explanation": "unsure", "issues": []}'
    with pytest.raises(RunnerError, match="PASS or FLAG"):
        runner.run(d, "t", call_model=lambda prompt: bad)


def test_verifier_json_requires_an_explanation():
    d = registry.load("verifier")
    with pytest.raises(RunnerError, match="explanation"):
        runner.run(d, "t", call_model=lambda prompt: '{"verdict": "PASS", "issues": []}')


def test_verifier_json_requires_issues_to_be_a_list():
    d = registry.load("verifier")
    bad = '{"verdict": "FLAG", "explanation": "x", "issues": "not a list"}'
    with pytest.raises(RunnerError, match="list"):
        runner.run(d, "t", call_model=lambda prompt: bad)


def test_verifier_json_tolerates_a_missing_issues_key():
    d = registry.load("verifier")
    out = runner.run(d, "t", call_model=lambda prompt:
                     '{"verdict": "PASS", "explanation": "clean"}')
    assert out == "PASS\n\nclean"


# --- lane resolution: absent [agents] config disables, fail closed --------------------


def test_an_absent_agents_config_disables_the_lane():
    settings = SimpleNamespace()                          # no .agents at all
    assert runner.lane_spec(settings, "cheap") is None
    with pytest.raises(RunnerError, match="disabled"):
        runner.call_model_for(settings, registry.load("summarizer"))


def test_a_lane_without_an_entry_disables_only_that_lane():
    settings = SimpleNamespace(agents={"strong": "sonnet"})
    assert runner.lane_spec(settings, "strong") == "sonnet"
    assert runner.lane_spec(settings, "cheap") is None
    with pytest.raises(RunnerError, match="cheap"):
        runner.call_model_for(settings, registry.load("summarizer"))


def test_the_configured_lane_spec_reaches_the_model_flag(monkeypatch):
    """Production wiring: [agents] cheap = "<spec>" becomes `claude -p --model <spec>`."""
    ran = {}

    def fake_run(argv, **kw):
        ran["argv"] = argv
        return SimpleNamespace(stdout='{"result": "3 lines", "session_id": "s"}',
                               stderr="", returncode=0)

    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    monkeypatch.setattr(runner.shutil, "which", lambda c: c)
    settings = SimpleNamespace(agents={"cheap": "openrouter/some-model"}, claude_cli="claude")
    call = runner.call_model_for(settings, registry.load("summarizer"))
    assert call("prompt text") == "3 lines"
    argv = ran["argv"]
    assert argv[0] == "claude" and "-p" in argv
    assert argv[argv.index("--model") + 1] == "openrouter/some-model"
    assert "--mcp-config" not in argv and "--allowedTools" not in argv


def test_a_model_call_without_an_envelope_is_an_error(monkeypatch):
    monkeypatch.setattr(runner.subprocess, "run",
                        lambda argv, **kw: SimpleNamespace(stdout="oops", stderr="", returncode=1))
    monkeypatch.setattr(runner.shutil, "which", lambda c: c)
    settings = SimpleNamespace(agents={"cheap": "m"}, claude_cli="claude")
    call = runner.call_model_for(settings, registry.load("summarizer"))
    with pytest.raises(RunnerError, match="no result"):
        call("prompt")


# --- the deterministic lane: a command, the same contract, no model ---------------------


def test_a_deterministic_def_runs_its_command(tmp_path):
    d = _def(tmp_path, "deterministic", command="echo deterministic output")
    assert runner.run(d, "ignored", cwd=tmp_path) == "deterministic output"


def test_the_deterministic_path_never_touches_call_model(tmp_path):
    """Spec: no model client is resolved — a call_model that raises still succeeds."""
    d = _def(tmp_path, "deterministic", command="echo fine")

    def boom(prompt):
        raise AssertionError("call_model must not run on the deterministic lane")

    assert runner.run(d, "t", call_model=boom, cwd=tmp_path) == "fine"


def test_a_nonzero_exit_is_a_runner_error_naming_the_code(tmp_path):
    d = _def(tmp_path, "deterministic", command="exit 3")
    with pytest.raises(RunnerError, match="exited 3"):
        runner.run(d, "t", cwd=tmp_path)


def test_a_deterministic_timeout_is_a_runner_error(tmp_path, monkeypatch):
    # _command_output now goes through procs.run_killing_tree (Popen, not
    # subprocess.run) so the timeout is faked at that seam; _kill_tree is stubbed
    # out so the fake pid is never handed to a real taskkill/killpg.
    class StallingProc:
        pid = 999999

        def communicate(self, timeout=None):
            raise subprocess.TimeoutExpired(cmd="x", timeout=timeout)

    monkeypatch.setattr(runner.procs.subprocess, "Popen", lambda *a, **kw: StallingProc())
    monkeypatch.setattr(runner.procs, "_kill_tree", lambda proc: None)
    d = _def(tmp_path, "deterministic", command="sleep 60")
    with pytest.raises(RunnerError, match="timed out"):
        runner.run(d, "t", cwd=tmp_path)


def test_an_empty_command_output_breaks_the_contract(tmp_path):
    d = _def(tmp_path, "deterministic", command="exit 0")
    with pytest.raises(RunnerError, match="empty"):
        runner.run(d, "t", cwd=tmp_path)


def test_the_deterministic_lane_has_no_model_client(tmp_path):
    with pytest.raises(RunnerError, match="deterministic"):
        runner.call_model_for(SimpleNamespace(agents={}), _def(tmp_path, "deterministic", "echo x"))


def test_the_shipped_queue_snapshot_runs_against_this_repo():
    """The real def's real command, over the real docs/directives/ — proves the lane."""
    d = registry.load("queue_snapshot")
    root = Path(__file__).resolve().parents[3]
    out = runner.run(d, "", cwd=root)
    assert "queue snapshot" in out and "directives" in out
    # Fail if the output is the empty-result message, indicating the regex didn't match.
    assert "no directives found" not in out, (
        "queue_snapshot found no directives; the regex pattern may not be "
        "handling CRLF line endings correctly"
    )


# --- the quarantine feed: the models registry gates lane resolution ------------


def test_a_probe_failed_model_is_refused_through_the_lane_path(tmp_path):
    """The compat probe's results under state_dir feed lane resolution: a spec
    it recorded failing is refused like an unconfigured lane."""
    results = tmp_path / "models" / "model_compat_results.json"
    results.parent.mkdir(parents=True)
    results.write_text(json.dumps({
        "run_at": "2026-09-28T12:00:00", "timeout_seconds": 60,
        "results": [{"model": "swe-2-medium", "task": "short_reply",
                     "ok": False, "error": "check_failed", "duration_s": 1.0}],
    }), encoding="utf-8")
    settings = SimpleNamespace(agents={"cheap": "swe-2-medium"},
                               claude_cli="claude", state_dir=tmp_path)
    with pytest.raises(RunnerError, match="compat probe"):
        runner.call_model_for(settings, registry.load("summarizer"))


def test_a_quarantined_model_is_refused_through_the_lane_path(tmp_path, monkeypatch):
    from agentflow_models import registry as model_registry
    quarantined = model_registry.Registry(models=(model_registry.Model(
        name="retired-model", provider="devin", lanes=("cheap",),
        quarantined=True, quarantine_reason="superseded"),))
    monkeypatch.setattr(model_registry, "load", lambda *a, **kw: quarantined)
    settings = SimpleNamespace(agents={"cheap": "retired-model"}, claude_cli="claude")
    with pytest.raises(RunnerError, match="quarantined"):
        runner.call_model_for(settings, registry.load("summarizer"))


def test_a_registered_model_on_its_lane_still_resolves(tmp_path, monkeypatch):
    """swe-2-medium is registered for the cheap lane; no probe file means no
    evidence, so the lane resolves and calls exactly as before."""
    ran = {}

    def fake_run(argv, **kw):
        ran["argv"] = argv
        return SimpleNamespace(stdout='{"result": "ok", "session_id": "s"}',
                               stderr="", returncode=0)

    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    monkeypatch.setattr(runner.shutil, "which", lambda c: c)
    settings = SimpleNamespace(agents={"cheap": "swe-2-medium"}, claude_cli="claude",
                               state_dir=tmp_path)
    call = runner.call_model_for(settings, registry.load("summarizer"))
    assert call("prompt") == "ok"
    assert ran["argv"][ran["argv"].index("--model") + 1] == "swe-2-medium"


def test_a_model_registered_for_another_lane_is_refused(tmp_path):
    """haiku ships registered for the cheap lane only - asking it to carry the
    strong lane fails closed."""
    settings = SimpleNamespace(agents={"strong": "haiku"}, claude_cli="claude",
                               state_dir=tmp_path)
    with pytest.raises(RunnerError, match="not registered"):
        runner.call_model_for(settings, _def(tmp_path, "strong"))


def test_an_unregistered_spec_passes_the_quarantine_check(tmp_path, monkeypatch):
    """A spec the shipped catalog never listed gets no opinion - installs may
    point lanes at models the repo does not ship."""
    monkeypatch.setattr(runner.subprocess, "run",
                        lambda argv, **kw: SimpleNamespace(
                            stdout='{"result": "ok", "session_id": "s"}',
                            stderr="", returncode=0))
    monkeypatch.setattr(runner.shutil, "which", lambda c: c)
    settings = SimpleNamespace(agents={"cheap": "openrouter/whatever:free"},
                               claude_cli="claude", state_dir=tmp_path)
    call = runner.call_model_for(settings, registry.load("summarizer"))
    assert call("prompt") == "ok"


# --- the free lane: a model spec, but only a marked free-pool one ------------------------


def test_the_free_lane_fails_closed_when_unconfigured(tmp_path):
    settings = SimpleNamespace(agents={})
    with pytest.raises(RunnerError, match="disabled"):
        runner.call_model_for(settings, _def(tmp_path, "free"))


def test_the_free_lane_refuses_a_spec_not_marked_free(tmp_path):
    settings = SimpleNamespace(agents={"free": "sonnet"}, claude_cli="claude")
    with pytest.raises(RunnerError, match="free_pools"):
        runner.call_model_for(settings, _def(tmp_path, "free"))


def test_a_spec_outside_free_pools_is_still_refused(tmp_path):
    settings = SimpleNamespace(
        agents={"free": "openrouter/paid-model", "free_pools": ["openrouter/x:free"]},
        claude_cli="claude")
    with pytest.raises(RunnerError, match="free_pools"):
        runner.call_model_for(settings, _def(tmp_path, "free"))


def test_the_free_lane_accepts_a_marked_free_spec(tmp_path, monkeypatch):
    ran = {}

    def fake_run(argv, **kw):
        ran["argv"] = argv
        return SimpleNamespace(stdout='{"result": "ok", "session_id": "s"}',
                               stderr="", returncode=0)

    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    monkeypatch.setattr(runner.shutil, "which", lambda c: c)
    settings = SimpleNamespace(
        agents={"free": "openrouter/x:free", "free_pools": ["openrouter/x:free"]},
        claude_cli="claude")
    call = runner.call_model_for(settings, _def(tmp_path, "free"))
    assert call("prompt") == "ok"
    assert ran["argv"][ran["argv"].index("--model") + 1] == "openrouter/x:free"


# --- the context cap + session registration (Context_Subagent_Caps_Directive) -------


# --- [agents] harness: which CLI the specialist lanes run through ---------------


def test_an_explicit_claude_harness_runs_claude_p(monkeypatch):
    """`harness = "claude"` is the default spelled out: the same `claude -p
    --output-format json` argv the lane has always run."""
    ran = {}

    def fake_run(argv, **kw):
        ran["argv"] = argv
        return SimpleNamespace(stdout='{"result": "ok", "session_id": "s"}',
                               stderr="", returncode=0)

    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    monkeypatch.setattr(runner.shutil, "which", lambda c: c)
    settings = SimpleNamespace(agents={"harness": "claude", "cheap": "m"}, claude_cli="claude")
    call = runner.call_model_for(settings, registry.load("summarizer"))
    assert call("prompt") == "ok"
    argv = ran["argv"]
    assert argv[0] == "claude" and argv[argv.index("--model") + 1] == "m"
    assert "--output-format" in argv


def test_the_devin_harness_runs_devin_p_with_no_lane_entries(tmp_path, monkeypatch):
    """`[agents] harness = "devin"` alone resolves a `devin -p` client: its
    model comes from the install's [dispatch] lanes, so no lane spec entry is
    needed and lane_spec's fail-closed check never runs on this path."""
    from directive_queue_mcp import config as queue_config
    from directive_queue_mcp import runner as dq_runner
    monkeypatch.setattr(queue_config, "cheap_model", lambda env=None: "swe-2-medium")
    monkeypatch.setattr(queue_config, "default_model", lambda env=None: "")
    monkeypatch.setattr(queue_config, "devin_cli_path", lambda env=None, which=None: None)
    monkeypatch.setattr(dq_runner, "write_devin_config", lambda path, **kw: path)
    ran = {}

    def fake_run(argv, **kw):
        ran["argv"] = argv
        return SimpleNamespace(stdout=" the note ", stderr="", returncode=0)

    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    monkeypatch.setattr(runner.shutil, "which", lambda c: c)
    settings = SimpleNamespace(agents={"harness": "devin"}, devin_cli="devin",
                               state_dir=tmp_path / "state", workspace=tmp_path,
                               source=tmp_path / "agentflow.toml")
    call = runner.call_model_for(settings, registry.load("summarizer"))
    assert call("prompt") == "the note"
    argv = ran["argv"]
    assert argv[0] == "devin" and "-p" in argv
    assert argv[argv.index("--permission-mode") + 1] == "auto"
    assert "--config" in argv
    assert argv[argv.index("--model") + 1] == "swe-2-medium"
    assert "--output-format" not in argv


def test_the_harness_key_is_not_a_lane(tmp_path):
    """`harness` selects the CLI, not a model spec: lane_spec and free_specs
    ignore it, so an install that sets only harness keeps every lane unset."""
    settings = SimpleNamespace(agents={"harness": "devin"})
    assert runner.agents_harness(settings) == "devin"
    assert runner.lane_spec(settings, "cheap") is None
    assert "harness" not in runner.free_specs(settings)
    assert runner.agents_harness(SimpleNamespace()) == "claude"


def test_an_empty_agents_table_still_fails_closed():
    """No harness key = the claude path unchanged: an unconfigured lane refuses."""
    with pytest.raises(RunnerError, match="disabled"):
        runner.call_model_for(SimpleNamespace(agents={}), registry.load("summarizer"))


def test_an_explicit_claude_harness_still_fails_closed_on_a_missing_lane():
    settings = SimpleNamespace(agents={"harness": "claude"})
    with pytest.raises(RunnerError, match="disabled"):
        runner.call_model_for(settings, registry.load("summarizer"))


def test_a_bogus_harness_fails_closed():
    settings = SimpleNamespace(agents={"harness": "bogus"})
    with pytest.raises(RunnerError, match="harness"):
        runner.call_model_for(settings, registry.load("summarizer"))


def test_spec_call_passes_max_turns_and_registers_the_session(tmp_path, monkeypatch):
    """A specialist call is a launched subagent: --max-turns from [context]
    subagent_max rides the argv, and the transcript's session id lands in
    agents.jsonl against the caller's identity."""
    ran = {}

    def fake_run(argv, **kw):
        ran["argv"] = argv
        return SimpleNamespace(stdout='{"result": "ok", "session_id": "sess-9"}',
                               stderr="", returncode=0)

    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    monkeypatch.setattr(runner.shutil, "which", lambda c: c)
    from directive_queue_mcp import ids
    for var in (ids.ENV_ID, ids.ENV_PARENT, ids.ENV_WORK, ids.ENV_ACTOR):
        monkeypatch.delenv(var, raising=False)
    settings = SimpleNamespace(claude_cli="claude", state_dir=tmp_path)
    call = runner.spec_call(settings, "sonnet", timeout_s=60)
    assert call("prompt") == "ok"
    argv = ran["argv"]
    assert argv[argv.index("--max-turns") + 1] == "12"          # 60000 // 5000
    rec = ids.registry(tmp_path).get("sess-9")
    assert rec is not None and rec["kind"] == "specialist" and rec["model"] == "sonnet"
    assert rec["parent_id"]                                     # the caller's minted id
