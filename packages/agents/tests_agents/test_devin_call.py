"""The devin harness's model client: `devin -p` under the read-only role
config, plain-text stdout as the answer. subprocess and the install's
queue_config/devin-config writes are faked so no test touches a real CLI
or a real install."""
import subprocess
from types import SimpleNamespace

import pytest

from agentflow_agents import devin_call
from agentflow_agents.runner import RunnerError


def _settings(tmp_path, **kw):
    return SimpleNamespace(
        agents={"harness": "devin"},
        devin_cli="devin",
        state_dir=tmp_path / "state",
        workspace=tmp_path,
        source=tmp_path / "agentflow.toml",
        **kw)


def _fake_install(monkeypatch, *, cheap="swe-2-medium", default=""):
    """The install seams devin_call resolves at build time: the dispatch lane
    models, the cli lookup, the run-config writer and subprocess itself."""
    from directive_queue_mcp import config as queue_config
    from directive_queue_mcp import runner as dq_runner
    monkeypatch.setattr(queue_config, "cheap_model", lambda env=None: cheap)
    monkeypatch.setattr(queue_config, "default_model", lambda env=None: default)
    monkeypatch.setattr(queue_config, "devin_cli_path", lambda env=None, which=None: None)
    written = {}

    def fake_write(path, **kw):
        written["path"], written["kw"] = path, kw
        return path

    monkeypatch.setattr(dq_runner, "write_devin_config", fake_write)
    return written


def _fake_run(monkeypatch, *, stdout="a note", stderr="", exc=None):
    ran = {}

    def fake(argv, **kw):
        ran["argv"], ran["kw"] = argv, kw
        if exc is not None:
            raise exc
        return SimpleNamespace(stdout=stdout, stderr=stderr, returncode=0)

    monkeypatch.setattr(devin_call.subprocess, "run", fake)
    monkeypatch.setattr(devin_call.shutil, "which", lambda c: c)
    return ran


def test_devin_call_runs_devin_p_under_the_readonly_config(tmp_path, monkeypatch):
    from directive_queue_mcp import config as queue_config
    written = _fake_install(monkeypatch)
    ran = _fake_run(monkeypatch, stdout="  the note  ")

    call = devin_call.devin_call(_settings(tmp_path), timeout_s=60)
    assert call("prompt text") == "the note"

    argv = ran["argv"]
    assert argv[0] == "devin" and "-p" in argv
    assert argv[argv.index("--permission-mode") + 1] == "auto"
    assert "--respect-workspace-trust" in argv
    assert "--config" in argv and argv[argv.index("--config") + 1].endswith("agentflow-devin-review.json")
    assert argv[argv.index("--model") + 1] == "swe-2-medium"
    assert "--output-format" not in argv
    # The read-only role rules, not the builder set: no test runner grant.
    allow, deny = written["kw"]["rules"]
    assert tuple(allow) == tuple(queue_config.READONLY_ALLOW_RULES)
    assert "Exec(uv run pytest)" not in allow
    assert tuple(deny) == tuple(queue_config.DEVIN_DENY_RULES + queue_config.READONLY_EXTRA_DENY_RULES)
    assert ran["kw"]["stdin"] is subprocess.DEVNULL


def test_devin_call_falls_back_to_the_default_lane(tmp_path, monkeypatch):
    _fake_install(monkeypatch, cheap="", default="swe-2-high")
    ran = _fake_run(monkeypatch)
    call = devin_call.devin_call(_settings(tmp_path), timeout_s=60)
    call("p")
    assert ran["argv"][ran["argv"].index("--model") + 1] == "swe-2-high"


def test_no_devin_model_configured_fails_closed(tmp_path, monkeypatch):
    _fake_install(monkeypatch, cheap="", default="")
    _fake_run(monkeypatch)
    with pytest.raises(RunnerError, match="no devin model"):
        devin_call.devin_call(_settings(tmp_path), timeout_s=60)


def test_a_timeout_is_a_runner_error(tmp_path, monkeypatch):
    _fake_install(monkeypatch)
    _fake_run(monkeypatch, exc=subprocess.TimeoutExpired(cmd="devin", timeout=60))
    call = devin_call.devin_call(_settings(tmp_path), timeout_s=60)
    with pytest.raises(RunnerError, match="timed out after 60s"):
        call("p")


def test_a_cli_that_will_not_start_is_a_runner_error(tmp_path, monkeypatch):
    _fake_install(monkeypatch)
    _fake_run(monkeypatch, exc=OSError("no such file"))
    call = devin_call.devin_call(_settings(tmp_path), timeout_s=60)
    with pytest.raises(RunnerError, match="could not start"):
        call("p")


def test_empty_stdout_is_a_runner_error_carrying_the_output_tail(tmp_path, monkeypatch):
    _fake_install(monkeypatch)
    _fake_run(monkeypatch, stdout="   ", stderr="devin complained")
    call = devin_call.devin_call(_settings(tmp_path), timeout_s=60)
    with pytest.raises(RunnerError, match="devin complained"):
        call("p")
