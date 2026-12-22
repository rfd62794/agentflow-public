"""The recording helper stubs: real background helpers become recorded no-ops
by default, `popen=` and non-helper argvs pass through, and
@pytest.mark.real_helpers is the opt-in (directive §3.1/§3.5)."""

import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import agentflow_loop.resource_sampler as rs
from agentflow_loop import chrome_watchdog as cw
from devin_cli_mcp import launch
from directive_queue_mcp import service
from tests_queue.test_service import add_directive, ws  # noqa: F401  (fixture)

# Captured at import - before the autouse stub can touch them - for the
# real_helpers identity check.
REAL_SPAWN = rs.spawn
REAL_DETACHED = launch.launch_detached
REAL_KILL_PIDS = cw._kill_pids


def test_the_autouse_stub_records_the_sampler_argv_and_starts_nothing(
        tmp_path, monkeypatch, helper_launches):
    """test_spawn_builds_the_detached_watcher_argv's assertion shape - but the
    argv comes from the recorder, because no process existed to build it."""
    popen = MagicMock()
    monkeypatch.setattr(subprocess, "Popen", popen)
    ok = rs.spawn(999, agent_kind="x", state_dir=tmp_path)
    assert ok is True
    assert popen.call_count == 0                          # no real Popen
    calls = helper_launches.for_helper("resource_sampler")
    assert len(calls) == 1
    argv = calls[0].argv
    assert argv[argv.index("-m") + 1] == "agentflow_loop.resource_sampler"
    for pair in (("--pid", "999"), ("--kind", "x"),
                 ("--state-dir", str(tmp_path))):
        assert pair[0] in argv and pair[1] in argv


def test_a_caller_supplied_popen_passes_straight_through(
        tmp_path, helper_launches):
    """The seam style test_resource_sampler uses: popen= means the caller owns
    the process factory, so the real function runs and nothing is recorded."""
    seen = {}
    ok = rs.spawn(4242, agent_kind="devin", state_dir=tmp_path,
                  popen=lambda argv, **kw: seen.update(argv=argv, kw=kw))
    assert ok is True
    assert "agentflow_loop.resource_sampler" in seen["argv"]
    assert helper_launches.calls == []


def test_launch_detached_passes_through_a_non_helper_argv(
        tmp_path, monkeypatch, helper_launches):
    """A real-agent (or fake-script) argv goes to the real function - tests
    like test_launch.py's patch underneath and see their own pid."""
    monkeypatch.setattr(launch, "_spawn_on_desktop", lambda *a, **k: None)
    fake = MagicMock(return_value=SimpleNamespace(pid=777))
    monkeypatch.setattr(launch.subprocess, "Popen", fake)
    pid = launch.launch_detached([sys.executable, "-c", "pass"], tmp_path,
                                 tmp_path / "l.log")
    assert pid == 777 and fake.called
    assert helper_launches.for_helper("devin_launch") == []


def test_launch_detached_records_a_helper_argv_and_returns_a_fake_pid(
        tmp_path, monkeypatch, helper_launches):
    """The dispatch.py sampler/supervisor route: nothing real launches."""
    real = MagicMock(side_effect=AssertionError("real launch_detached ran"))
    monkeypatch.setattr(launch, "_spawn_on_desktop", real)
    monkeypatch.setattr(launch.subprocess, "Popen", real)
    pid = launch.launch_detached(
        [sys.executable, "-m", "agentflow_loop.resource_sampler",
         "--pid", "1", "--state-dir", str(tmp_path)],
        tmp_path, tmp_path / "s.log")
    assert isinstance(pid, int) and pid > 1
    assert real.call_count == 0
    calls = helper_launches.for_helper("devin_launch")
    assert len(calls) == 1
    assert "agentflow_loop.resource_sampler" in calls[0].argv


def test_the_chrome_kill_is_a_recorded_no_op(monkeypatch, helper_launches):
    run = MagicMock()
    monkeypatch.setattr(subprocess, "run", run)
    assert cw._kill_pids([123, 456]) == []
    assert run.call_count == 0                            # no taskkill ran
    assert len(helper_launches.for_helper("chrome_kill")) == 1


def test_a_dispatch_records_the_sampler_launch_without_starting_it(
        ws, tmp_path, helper_launches):                                        # noqa: F811
    """The test_agent_type_dispatch shape: a faked launch previously started a
    real detached sampler with --state-dir under the test's temp dir; now the
    recorder holds that exact argv and no process ever existed."""
    repo, _ = ws
    add_directive(repo, "Queued", "claude")
    out = service.approve("DemoRepo", "Phase_1_Directive.md",
                          actor="robert-claude")
    assert out["status"] == "In progress", out
    calls = helper_launches.for_helper("resource_sampler")
    assert len(calls) == 1
    argv = calls[0].argv
    assert "agentflow_loop.resource_sampler" in argv
    for pair in (("--pid", "999"), ("--state-dir", str(tmp_path))):
        assert pair[0] in argv and pair[1] in argv


@pytest.mark.real_helpers
def test_real_helpers_restores_the_real_functions(helper_launches):
    assert rs.spawn is REAL_SPAWN
    assert launch.launch_detached is REAL_DETACHED
    assert cw._kill_pids is REAL_KILL_PIDS
    assert helper_launches.calls == []
