"""heavy_run: the front door admits once, runs the command untouched, releases
its lease on every outcome, and never lets a nested run re-enter the gate."""

import io
from types import SimpleNamespace

import pytest

from agentflow_loop import cli, heavy_lease, heavy_run
from agentflow_loop.cli_commands import heavy as heavy_cli


class Clock:
    def __init__(self):
        self.wall = 1000.0
        self.mono = 0.0
        self.sleeps = []

    def time(self):
        return self.wall

    def monotonic(self):
        return self.mono

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.mono += seconds
        self.wall += seconds


def _settings(tmp_path, min_ram=1.5):
    return SimpleNamespace(state_dir=tmp_path, harness={}, name="test-install",
                           limits=SimpleNamespace(min_free_ram_gb=min_ram))


def _seams(clock, **extra):
    seams = {"free_ram": lambda: 9.0,
             "now": clock.time,
             "monotonic": clock.monotonic,
             "sleep": clock.sleep,
             "pid_alive": lambda pid: True,
             "which": lambda name: f"/resolved/{name}",
             "env": {},
             "log": lambda line: None}
    seams.update(extra)
    return seams


def _runner(calls, code=0):
    def run(argv, *, env):
        calls.append((list(argv), dict(env)))
        return code
    return run


@pytest.mark.parametrize("code", [0, 7])
def test_the_commands_exit_code_passes_through_and_the_lease_is_released(
        tmp_path, code):
    clock = Clock()
    calls = []
    rc = heavy_run.run(["tool", "--flag"], _settings(tmp_path),
                       runner=_runner(calls, code), **_seams(clock))
    assert rc == code
    assert calls[0][0] == ["/resolved/tool", "--flag"]
    token = calls[0][1][heavy_run.LEASE_ENV]
    assert token.startswith("run:test-install:")
    assert heavy_lease.read(tmp_path) is None          # success and failure alike


def test_a_posix_signal_death_returns_128_plus_the_signal(tmp_path):
    clock = Clock()
    rc = heavy_run.run(["tool"], _settings(tmp_path),
                       runner=_runner([], -15), **_seams(clock))
    assert rc == 143


def test_command_not_found_exits_127_never_runs_and_releases_the_lease(tmp_path):
    clock = Clock()
    calls = []
    err = io.StringIO()
    rc = heavy_run.run(["missing-tool"], _settings(tmp_path), err=err,
                       runner=_runner(calls),
                       **_seams(clock, which=lambda name: None))
    assert rc == 127
    assert calls == []
    assert heavy_lease.read(tmp_path) is None
    assert "command not found: missing-tool" in err.getvalue()


def test_ctrl_c_returns_130_and_releases_the_lease(tmp_path):
    clock = Clock()

    def interrupted(argv, *, env):
        raise KeyboardInterrupt

    rc = heavy_run.run(["tool"], _settings(tmp_path), runner=interrupted,
                       **_seams(clock))
    assert rc == 130
    assert heavy_lease.read(tmp_path) is None


def test_give_up_exits_75_prints_the_last_reason_and_never_runs(tmp_path):
    clock = Clock()
    calls = []
    err = io.StringIO()
    rc = heavy_run.run(["tool"], _settings(tmp_path), wait_s=20, err=err,
                       runner=_runner(calls),
                       **_seams(clock, free_ram=lambda: 1.0))
    assert rc == 75
    assert calls == []
    assert clock.sleeps == [15.0, 5.0]
    assert "waiting: 1.0 GB free, needs 4.0" in err.getvalue()
    assert heavy_lease.read(tmp_path) is None


def test_reclaim_happens_on_the_first_poll_only(tmp_path):
    clock = Clock()
    readings = [2.0, 2.0, 2.0, 9.0]
    probes = []
    reclaims = []

    def probe():
        probes.append(1)
        return readings[min(len(probes) - 1, len(readings) - 1)]

    def reclaim(settings, need):
        reclaims.append(need)
        return SimpleNamespace(steps=[], note="")

    rc = heavy_run.run(["tool"], _settings(tmp_path), runner=_runner([]),
                       reclaim=reclaim, **_seams(clock, free_ram=probe))
    assert rc == 0
    assert reclaims == [4.0]
    assert len(probes) == 4                            # one re-measure, not one per poll
    assert clock.sleeps == [15.0, 15.0]


def test_a_live_verify_lease_makes_the_run_wait(tmp_path):
    clock = Clock()
    state = _settings(tmp_path)
    assert heavy_lease.acquire(tmp_path, "verify-holder", "verify", 111,
                               clock.time(), lambda pid: True, 7200)
    released = []
    real_sleep = clock.sleep

    def sleep_and_release(seconds):
        real_sleep(seconds)
        if not released:
            released.append(True)
            heavy_lease.release(tmp_path, "verify-holder")

    calls = []
    rc = heavy_run.run(["tool"], state, runner=_runner(calls),
                       **_seams(clock, sleep=sleep_and_release))
    assert rc == 0 and len(calls) == 1
    assert clock.sleeps == [15.0]
    assert heavy_lease.read(tmp_path) is None


def test_a_nested_run_with_the_current_lease_skips_admission_and_releases_nothing(
        tmp_path):
    clock = Clock()
    assert heavy_lease.acquire(tmp_path, "run-token", "run", 222, clock.time(),
                               lambda pid: True, 7200)
    calls = []
    rc = heavy_run.run(["inner"], _settings(tmp_path), runner=_runner(calls),
                       **_seams(clock, free_ram=lambda: 0.1,
                                env={heavy_run.LEASE_ENV: "run-token"}))
    assert rc == 0 and len(calls) == 1
    assert calls[0][1][heavy_run.LEASE_ENV] == "run-token"
    assert heavy_lease.read(tmp_path)["holder"] == "run-token"


def test_a_stale_nested_value_gates_normally(tmp_path):
    clock = Clock()
    calls = []
    rc = heavy_run.run(["tool"], _settings(tmp_path), wait_s=0,
                       runner=_runner(calls),
                       **_seams(clock, free_ram=lambda: 0.5,
                                env={heavy_run.LEASE_ENV: "stale-token"}))
    assert rc == 75 and calls == []


def test_need_gb_below_the_mode_floor_is_raised_to_it_before_admission(tmp_path):
    clock = Clock()
    calls = []
    err = io.StringIO()
    rc = heavy_run.run(["tool"], _settings(tmp_path, min_ram=6.0), need_gb=2.0,
                       wait_s=0, err=err, runner=_runner(calls),
                       **_seams(clock, free_ram=lambda: 5.0))
    assert rc == 75 and calls == []
    assert "needs 6.0" in err.getvalue()


def test_an_empty_command_prints_usage_and_exits_2(tmp_path):
    err = io.StringIO()
    assert heavy_run.run([], _settings(tmp_path), err=err) == 2
    assert heavy_run.USAGE in err.getvalue()


def test_the_cli_drops_one_leading_separator_before_running(monkeypatch, tmp_path):
    seen = {}
    monkeypatch.setattr(heavy_cli, "load_settings", lambda: _settings(tmp_path))

    def fake_run(argv, settings, **kwargs):
        seen.update(argv=list(argv), kwargs=kwargs)
        return 0

    monkeypatch.setattr(heavy_run, "run", fake_run)
    assert cli.main(["heavy", "run", "--need-gb", "2", "--", "tool", "x"]) == 0
    assert seen["argv"] == ["tool", "x"]
    assert seen["kwargs"]["need_gb"] == 2.0


def test_the_cli_with_no_settings_exits_2(monkeypatch):
    monkeypatch.setattr(heavy_cli, "load_settings", lambda: None)
    assert cli.main(["heavy", "run", "--", "tool"]) == 2


def test_the_real_runner_keeps_stdio_and_passes_the_hidden_window_flag(monkeypatch):
    seen = {}

    def fake_subprocess_run(argv, **kwargs):
        seen.update(argv=argv, kwargs=kwargs)
        return SimpleNamespace(returncode=3)

    monkeypatch.setattr(heavy_run.subprocess, "run", fake_subprocess_run)
    monkeypatch.setattr(heavy_run, "_creation_flags", lambda: 0x08000000)
    assert heavy_run._run_process(["tool", 1], env={"A": "1"}) == 3
    assert seen["argv"] == ["tool", "1"]
    assert seen["kwargs"] == {"env": {"A": "1"}, "creationflags": 0x08000000}


def test_creation_flags_are_zero_off_windows(monkeypatch):
    monkeypatch.setattr(heavy_run.os, "name", "posix")
    assert heavy_run._creation_flags() == 0
