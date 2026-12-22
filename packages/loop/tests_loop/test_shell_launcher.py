"""shell_launcher: ensure_running's idempotence and the pulse --serve loop."""

import json
import os
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from agentflow_loop import shell_launcher as launcher
from agentflow_loop import shell_liveness as liv

ALIVE = lambda *a: True    # noqa: E731
DEAD = lambda *a: False    # noqa: E731


def _settings(tmp_path):
    return SimpleNamespace(state_dir=tmp_path / "state", name="test-install")


def _liveness(pid_alive):
    """The real liveness module with the process check faked - read/claim/
    release/adopt/write_heartbeat on real files, no real processes."""
    return SimpleNamespace(
        read=lambda sd, now=None: liv.read(sd, pid_alive=pid_alive, now=now),
        claim=lambda sd, pid, now=None: liv.claim(sd, pid, pid_alive=pid_alive, now=now),
        adopt=liv.adopt,
        release=liv.release,
        owns=getattr(liv, "owns", None),
        write_heartbeat=liv.write_heartbeat)


def _pid_file(sd, pid):
    liv.pid_path(sd).parent.mkdir(parents=True, exist_ok=True)
    liv.pid_path(sd).write_text(json.dumps({"pid": pid, "started": None}),
                                encoding="utf-8")


def test_first_up_starts_the_supervisor(tmp_path):
    st = _settings(tmp_path)
    spawned = []
    out = launcher.ensure_running(st, liveness=_liveness(ALIVE),
                                  spawn=lambda: spawned.append(1) or 4242)
    assert out.status == "started" and out.pid == 4242 and spawned == [1]
    # the claim now names the child, not the `up` process
    assert json.loads(liv.pid_path(st.state_dir).read_text())["pid"] == 4242


def test_second_up_does_not_start_second_supervisor(tmp_path):
    st = _settings(tmp_path)
    spawned = []
    spawn = lambda: spawned.append(1) or 4242  # noqa: E731
    first = launcher.ensure_running(st, liveness=_liveness(ALIVE), spawn=spawn)
    assert first.status == "started"
    # heartbeat fresh so the claim reads alive + not stale
    liv.write_heartbeat(st.state_dir, 4242)
    second = launcher.ensure_running(st, liveness=_liveness(ALIVE), spawn=spawn)
    assert second.status == "already_running" and second.pid == 4242
    assert spawned == [1]                       # still exactly one spawn


def test_a_dead_supervisor_claim_is_reclaimed_once(tmp_path):
    st = _settings(tmp_path)
    st.state_dir.mkdir(parents=True)
    _pid_file(st.state_dir, 1111)               # dead holder left its pid file
    out = launcher.ensure_running(st, liveness=_liveness(DEAD),
                                  spawn=lambda: 5555)
    assert out.status == "reclaimed" and out.pid == 5555
    assert json.loads(liv.pid_path(st.state_dir).read_text())["pid"] == 5555


def test_a_failed_spawn_is_returned_not_raised(tmp_path):
    st = _settings(tmp_path)
    def boom():
        raise OSError("no pythonw")
    out = launcher.ensure_running(st, liveness=_liveness(DEAD), spawn=boom)
    assert out.status == "failed" and out.pid is None and "no pythonw" in out.detail
    assert not liv.pid_path(st.state_dir).exists()   # claim released again


def test_serve_loop_heartbeat_and_exception_fence(tmp_path):
    st = _settings(tmp_path)
    runs, logs, sleeps = [], [], []

    def run(settings):
        runs.append(1)
        if len(runs) == 1:
            raise RuntimeError("step bug")      # fenced: the loop survives it

    def sleep(_s):
        sleeps.append(1)
        raise KeyboardInterrupt                  # Ctrl-C: release + clean exit

    rc = launcher.serve(st, interval_s=0, run=run, sleep=sleep,
                        liveness=_liveness(DEAD), log=logs.append)
    assert rc == 0
    assert len(runs) == 1                        # the bug did not kill the loop
    assert any("step bug" in m for m in logs)
    # heartbeat was written, the pid claim released
    hb = json.loads(liv.heartbeat_path(st.state_dir).read_text())
    assert hb["pid"] == os.getpid()
    assert not liv.pid_path(st.state_dir).exists()


def test_serve_writes_a_heartbeat_every_tick(tmp_path):
    st = _settings(tmp_path)
    ticks = []

    def sleep(_s):
        if len(ticks) >= 3:
            raise KeyboardInterrupt

    def run(settings):
        ticks.append(time.time())

    rc = launcher.serve(st, interval_s=0, run=run, sleep=sleep,
                        liveness=_liveness(DEAD), log=lambda m: None)
    assert rc == 0 and len(ticks) == 3
    assert liv.heartbeat_path(st.state_dir).exists()
    assert not liv.pid_path(st.state_dir).exists()


def test_serve_retries_claim_through_the_adopt_handoff(tmp_path):
    """`up` claims with its own pid, then adopts the child's. A serve that
    claims inside that window must retry, not exit - once the file names its
    own pid the claim succeeds."""
    st = _settings(tmp_path)
    st.state_dir.mkdir(parents=True)
    _pid_file(st.state_dir, 9999)               # the `up` parent, mid-handoff
    sleeps = []

    def sleep(_s):
        sleeps.append(1)
        if len(sleeps) == 1:
            liv.adopt(st.state_dir, os.getpid())   # parent finishes the handoff
        else:
            raise KeyboardInterrupt

    rc = launcher.serve(st, interval_s=0, run=lambda s: None, sleep=sleep,
                        liveness=_liveness(ALIVE), log=lambda m: None)
    assert rc == 0
    assert liv.heartbeat_path(st.state_dir).exists()
    assert not liv.pid_path(st.state_dir).exists()   # released on exit


def test_second_serve_on_a_held_claim_is_a_noop(tmp_path):
    st = _settings(tmp_path)
    st.state_dir.mkdir(parents=True)
    _pid_file(st.state_dir, 4242)               # live owner
    logs = []
    rc = launcher.serve(st, run=lambda s: None, sleep=lambda s: None,
                        liveness=_liveness(ALIVE), log=logs.append)
    assert rc == 0 and any("another supervisor" in m for m in logs)


def test_shell_task_command_string(tmp_path):
    """The generated PowerShell registers `AgentFlow Shell`: AtLogOn + 5-minute
    re-try, IgnoreNew, restart-on-failure, no time limit, `up --detach`. The
    test asserts the string only - nothing is registered."""
    from agentflow_loop import install_task
    cmd = install_task.shell_command(SimpleNamespace())
    assert "AgentFlow Shell" in cmd
    assert "af_direct.py" in cmd and "up --detach" in cmd
    assert "AtLogOn" in cmd and "Minutes 5" in cmd
    assert "IgnoreNew" in cmd
    assert "-RestartCount 3" in cmd and "RestartInterval" in cmd
    assert "([TimeSpan]::Zero)" in cmd


# --- the heartbeat around a pass, and a supervisor that lost its claim ----------


def _leftover_heartbeat(sd, age_s=3600):
    """The heartbeat an earlier run left behind."""
    liv.write_heartbeat(sd, 4000,
                        now=datetime.now(timezone.utc) - timedelta(seconds=age_s))


def _wait_for(predicate, timeout_s=5.0):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return False


def test_up_beats_right_after_the_claim_so_a_second_up_attaches(tmp_path):
    """The new supervisor is still in its first pass: only the leftover
    heartbeat is on disk unless `up` writes one with its claim."""
    st = _settings(tmp_path)
    _leftover_heartbeat(st.state_dir)
    spawned = []

    def spawn():
        spawned.append(5000 + len(spawned))
        return spawned[-1]

    first = launcher.ensure_running(st, liveness=_liveness(ALIVE), spawn=spawn)
    second = launcher.ensure_running(st, liveness=_liveness(ALIVE), spawn=spawn)
    assert first.pid == 5000
    assert (second.status, second.pid) == ("already_running", 5000)
    assert spawned == [5000]


def test_serve_beats_before_the_first_pass(tmp_path):
    st = _settings(tmp_path)
    _leftover_heartbeat(st.state_dir)
    ages = []

    def run(settings):
        ages.append(liv.heartbeat_age_s(settings.state_dir))
        raise KeyboardInterrupt

    launcher.serve(st, interval_s=0, run=run, sleep=lambda s: None,
                   liveness=_liveness(DEAD), log=lambda m: None)
    assert ages and ages[0] < 60


def test_serve_beats_during_a_pass_but_not_past_the_ceiling(tmp_path, monkeypatch):
    """A long pass keeps the supervisor alive to the watchdog; a pass past the
    hard ceiling goes quiet, so a hung one is still detected."""
    st = _settings(tmp_path)
    now = [0.0]
    monkeypatch.setattr(launcher, "PASS_BEAT_S", 0.01, raising=False)
    monkeypatch.setattr(launcher, "_clock", lambda: now[0], raising=False)
    beats, seen = [], {}
    lv = _liveness(DEAD)

    def write(sd, pid, **kw):
        beats.append(now[0])
        return liv.write_heartbeat(sd, pid, **kw)

    lv.write_heartbeat = write

    def run(settings):
        before = len(beats)
        seen["during"] = _wait_for(lambda: len(beats) >= before + 3, timeout_s=3.0)
        now[0] = 901.0                       # past the 900 s ceiling
        time.sleep(0.1)                      # let a beat already in flight land
        quiet_from = len(beats)
        time.sleep(0.2)
        seen["after"] = len(beats) - quiet_from
        seen["ran"] = True

    def sleep(_s):
        raise KeyboardInterrupt

    launcher.serve(st, interval_s=0, run=run, sleep=sleep, liveness=lv,
                   log=lambda m: None)
    assert seen == {"during": True, "after": 0, "ran": True}
    assert launcher.PASS_CEILING_S == 900


def test_serve_leaves_when_another_supervisor_takes_the_pid_file(tmp_path):
    st = _settings(tmp_path)
    runs, logs = [], []

    def run(settings):
        runs.append(1)
        if len(runs) == 1:
            _pid_file(settings.state_dir, 999999)        # superseded mid-pass
            liv.write_heartbeat(settings.state_dir, 999999)
        if len(runs) >= 4:
            raise KeyboardInterrupt

    rc = launcher.serve(st, interval_s=0, run=run, sleep=lambda s: None,
                        liveness=_liveness(DEAD), log=logs.append)
    assert rc == 0 and len(runs) == 1
    assert any("no longer names" in m for m in logs)
    # the successor's claim and heartbeat are left exactly as it wrote them
    assert json.loads(liv.pid_path(st.state_dir).read_text())["pid"] == 999999
    assert json.loads(liv.heartbeat_path(st.state_dir).read_text())["pid"] == 999999


def test_serve_leaves_when_the_pid_file_is_removed_between_passes(tmp_path):
    st = _settings(tmp_path)
    runs = []

    def run(settings):
        runs.append(1)
        if len(runs) >= 4:
            raise KeyboardInterrupt

    def sleep(_s):
        liv.pid_path(st.state_dir).unlink(missing_ok=True)

    rc = launcher.serve(st, interval_s=0, run=run, sleep=sleep,
                        liveness=_liveness(DEAD), log=lambda m: None)
    assert rc == 0 and len(runs) == 1
