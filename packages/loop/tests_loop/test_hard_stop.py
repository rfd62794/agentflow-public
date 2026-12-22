"""hard_stop.run_level / Journal / doctor_checks: the wall-clock cap on a level
that never returns, and the step journal behind the slowest-steps line.

The `spawn` seam lets a test say "the worker never finished" without a real
hang: it can run the target inline (so the journal sees its note_step calls)
and still report wait() -> False.
"""

import json
import subprocess
import threading
from datetime import datetime
from types import SimpleNamespace

import pytest

from agentflow_loop import hard_stop, pushing, tick_watchdog

NOW = datetime(2026, 10, 8, 16, 0)


class FakeClock:
    def __init__(self, t=0.0):
        self.t = t

    def __call__(self):
        return self.t


class _Hung:
    """spawn's worker stand-in: runs the target inline, then reports the wait
    timed out - 'the level never returned' without a real sleep."""

    def __init__(self, target, run=True):
        if run:
            target()
        self.ran = run

    def wait(self, timeout_s):
        return False


def hang_spawn(target):
    return _Hung(target)


class _Done:
    """A worker that finished inside its window."""

    def __init__(self, target):
        self.thread = threading.Thread(target=target, daemon=True)
        self.thread.start()
        self.thread.join(5)

    def wait(self, timeout_s):
        return True


def done_spawn(target):
    return _Done(target)


# --- run_level ----------------------------------------------------------------


def test_a_returning_level_gives_its_value_back():
    out = hard_stop.run_level(lambda: {"watched": True}, timeout_s=30)
    assert out.value == {"watched": True} and not out.timed_out and out.error is None


def test_a_raised_level_gives_its_exception_back():
    def boom():
        raise RuntimeError("watch exploded")

    out = hard_stop.run_level(boom, timeout_s=30)
    assert isinstance(out.error, RuntimeError) and not out.timed_out


def test_a_worker_past_its_cap_is_abandoned_named_after_its_last_step():
    clock = FakeClock()

    def level():
        tick_watchdog.note_step("watch")
        clock.t = 400.0                      # the 'stall': the clock moved, the step never did

    out = hard_stop.run_level(level, timeout_s=300, clock=clock, spawn=hang_spawn)
    assert out.timed_out and out.step == "watch" and out.elapsed_s == 400.0


def test_a_level_that_never_noted_a_step_is_stopped_at_start():
    out = hard_stop.run_level(lambda: None, timeout_s=10,
                              clock=FakeClock(), spawn=hang_spawn)
    assert out.timed_out and out.step == "start"


def test_no_cap_means_no_abandoning():
    out = hard_stop.run_level(lambda: "ok", timeout_s=0, spawn=done_spawn)
    assert out.value == "ok" and not out.timed_out
    out = hard_stop.run_level(lambda: "ok", timeout_s=None, spawn=done_spawn)
    assert out.value == "ok"


def test_step_durations_come_out_of_the_journal():
    clock = FakeClock()

    def level():
        clock.t = 20.0
        tick_watchdog.note_step("watch")
        clock.t = 45.0
        tick_watchdog.note_step("queue push")
        clock.t = 50.0

    out = hard_stop.run_level(level, timeout_s=90, clock=clock, spawn=done_spawn)
    assert out.elapsed_s == 50.0
    assert dict(out.steps) == {"start": 20.0, "watch": 25.0, "queue push": 5.0}


def test_the_journal_slot_is_thread_local_and_cleared_afterwards():
    hard_stop.run_level(lambda: tick_watchdog.note_step("watch"),
                        timeout_s=30, spawn=done_spawn)
    assert getattr(tick_watchdog._journal, "current", None) is None
    tick_watchdog.note_step("after")         # no journal here: nothing happens


class _LiveChild:
    def __init__(self, pid=4321, started=200.0):
        self.pid = pid
        self.started = started

    def poll(self):
        return None


def test_a_timed_out_workers_registered_child_tree_is_killed_after_grace(monkeypatch):
    """The inline spawn seam registers a fake child inside the worker, then keeps
    answering still-running: run_level waits the timeout, waits the grace, and
    tree-kills only after the pid plus start-time identity proves it is the same
    process."""
    waits = []
    kills = []

    class Hung:
        def __init__(self, target):
            target()

        def wait(self, timeout_s):
            waits.append(timeout_s)
            return False

    def level():
        hard_stop.register_child(_LiveChild())

    monkeypatch.setattr(hard_stop, "_pid_alive",
                        lambda pid, started=None: pid == 4321 and started == 200.0)
    monkeypatch.setattr(hard_stop, "_kill_tree", kills.append)
    out = hard_stop.run_level(level, timeout_s=10, kill_grace_s=7,
                              clock=FakeClock(), spawn=Hung)
    assert out.timed_out
    assert waits == [10, 7]
    assert kills == [4321]


def test_grace_zero_kills_a_registered_child_without_the_extra_wait(monkeypatch):
    waits = []
    kills = []

    class Hung:
        def __init__(self, target):
            target()

        def wait(self, timeout_s):
            waits.append(timeout_s)
            return False

    def level():
        hard_stop.register_child(_LiveChild(pid=7777, started=300.0))

    monkeypatch.setattr(hard_stop, "_pid_alive",
                        lambda pid, started=None: pid == 7777 and started == 300.0)
    monkeypatch.setattr(hard_stop, "_kill_tree", kills.append)
    out = hard_stop.run_level(level, timeout_s=10, kill_grace_s=0,
                              clock=FakeClock(), spawn=Hung)
    assert out.timed_out
    assert waits == [10]
    assert kills == [7777]


def test_a_detached_worker_is_abandoned_without_grace_or_kill(monkeypatch):
    """reap_children=False is the detach contract (directive 3.5): past its
    share the worker is abandoned with no grace wait inside the caller's
    share and no tree-kill - its children keep their own timeouts."""
    waits = []
    kills = []

    class Hung:
        def __init__(self, target):
            target()

        def wait(self, timeout_s):
            waits.append(timeout_s)
            return False

    def level():
        hard_stop.register_child(_LiveChild())

    monkeypatch.setattr(hard_stop, "_pid_alive", lambda pid, started=None: True)
    monkeypatch.setattr(hard_stop, "_kill_tree", kills.append)
    out = hard_stop.run_level(level, timeout_s=10, kill_grace_s=7,
                              clock=FakeClock(), spawn=Hung, reap_children=False)
    assert out.timed_out and out.worker is not None
    assert waits == [10]                     # no grace wait
    assert kills == []                       # no tree-kill


def test_an_enclosing_hard_stop_never_reaps_a_detached_workers_children(monkeypatch):
    """A detached worker nested inside a reaping one (the doctor inside the
    watch step inside the flow level): the outer timeout reaps the outer
    worker's own child but not the child the detached worker spawned."""
    kills = []

    class Hung:
        def __init__(self, target):
            target()

        def wait(self, timeout_s):
            return False

    def detached():
        hard_stop.register_child(_LiveChild(pid=9001, started=1.0))

    def outer():
        hard_stop.register_child(_LiveChild(pid=8001, started=2.0))
        hard_stop.run_level(detached, timeout_s=5, clock=FakeClock(), spawn=Hung,
                            reap_children=False)

    monkeypatch.setattr(hard_stop, "_pid_alive", lambda pid, started=None: True)
    monkeypatch.setattr(hard_stop, "_kill_tree", kills.append)
    out = hard_stop.run_level(outer, timeout_s=10, kill_grace_s=0,
                              clock=FakeClock(), spawn=Hung)
    assert out.timed_out
    assert kills == [8001]


@pytest.mark.skipif(hard_stop.os.name == "nt", reason="POSIX process-group kill")
def test_the_group_kill_only_takes_a_group_the_child_leads(monkeypatch):
    """A registered child sharing a process group (not started by run_process's
    start_new_session) is killed alone - killpg there would take the group's
    other members, the supervisor included."""
    calls = []
    monkeypatch.setattr(hard_stop.os, "killpg", lambda g, sig: calls.append(("killpg", g)))
    monkeypatch.setattr(hard_stop.os, "kill", lambda p, sig: calls.append(("kill", p)))
    monkeypatch.setattr(hard_stop.os, "getpgid", lambda p: 111)
    hard_stop._kill_tree(222)                # shares group 111: the pid alone
    hard_stop._kill_tree(111)                # leads group 111: the whole group
    assert calls == [("kill", 222), ("killpg", 111)]


def test_a_recycled_or_unproven_pid_is_never_tree_killed(monkeypatch):
    kills = []
    child = hard_stop.ChildProcess(pid=4321, started=200.0, proc=_LiveChild())
    monkeypatch.setattr(hard_stop, "_pid_alive", lambda pid, started=None: False)
    monkeypatch.setattr(hard_stop, "_kill_tree", kills.append)
    assert not hard_stop._kill_child_tree(child)
    assert kills == []


class _HungPopen:
    instances = []

    def __init__(self, argv, **kw):
        self.argv = argv
        self.kw = kw
        self.pid = 5150
        self.started = 900.0
        self.returncode = None
        type(self).instances.append(self)

    def communicate(self, input=None, timeout=None):
        raise subprocess.TimeoutExpired(self.argv, timeout)

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.returncode = -9
        return self.returncode

    def kill(self):
        self.killed = True


class _UnprovenHungPopen(_HungPopen):
    """A hung child whose creation time nobody can read (macOS: no /proc)."""

    def __init__(self, argv, **kw):
        super().__init__(argv, **kw)
        self.started = None
        self.killed = False


def test_run_process_timeout_kills_the_child_tree_and_reraises(monkeypatch):
    """communicate(timeout=) expiring is the conversion contract: the pipe is not
    merely abandoned, the registered tree is killed and the caller still sees the
    subprocess.run-shaped TimeoutExpired."""
    _HungPopen.instances = []
    kills = []
    monkeypatch.setattr(hard_stop.subprocess, "Popen", _HungPopen)
    monkeypatch.setattr(hard_stop, "_pid_alive",
                        lambda pid, started=None: pid == 5150 and started == 900.0)
    monkeypatch.setattr(hard_stop, "_kill_tree", kills.append)
    with pytest.raises(subprocess.TimeoutExpired):
        hard_stop.run_process(["git", "status"], timeout_s=5, text=True,
                              encoding="utf-8")
    assert kills == [5150]
    proc = _HungPopen.instances[0]
    assert not getattr(proc, "killed", False)       # the tree kill did it, no fallback
    assert proc.kw["stdout"] is subprocess.PIPE
    assert proc.kw["stderr"] is subprocess.PIPE
    assert proc.kw["stdin"] is subprocess.DEVNULL
    assert proc.kw["text"] is True


def test_run_process_timeout_without_a_start_time_still_kills_the_direct_child(
        monkeypatch, caplog):
    """No creation-time identity (no /proc, or the probe failed) means no tree
    kill - but the live, unreaped Popen proves the pid is still ours, so the
    expiry kills the direct child through it instead of leaving it running."""
    _UnprovenHungPopen.instances = []
    kills = []
    monkeypatch.setattr(hard_stop.subprocess, "Popen", _UnprovenHungPopen)
    monkeypatch.setattr(hard_stop, "_proc_started", lambda pid: None)
    monkeypatch.setattr(hard_stop, "_pid_alive", lambda pid, started=None: True)
    monkeypatch.setattr(hard_stop, "_kill_tree", kills.append)
    with caplog.at_level("WARNING", logger=hard_stop.__name__):
        with pytest.raises(subprocess.TimeoutExpired):
            hard_stop.run_process(["gh", "auth", "token"], timeout_s=5, text=True)
    proc = _UnprovenHungPopen.instances[0]
    assert proc.killed is True
    assert proc.returncode == -9                     # waited on after the kill
    assert kills == []                               # no unproven tree kill
    assert "start time unknown for pid 5150" in caplog.text


def test_the_reaper_warns_about_a_child_with_no_start_time(caplog):
    registry = hard_stop.ChildRegistry()
    registry.add(hard_stop.ChildProcess(pid=4321, started=None, proc=_LiveChild()))
    with caplog.at_level("WARNING", logger=hard_stop.__name__):
        assert registry.kill_children() == []
    assert "start time unknown for pid 4321" in caplog.text


def test_a_converted_seams_communicate_timeout_kills_the_tree(monkeypatch):
    """pushing._run is one converted subprocess.run seam: its communicate timeout
    reaches run_process, the tree-kill boundary fires, and the seam keeps its old
    (-1, "") failure shape."""
    _HungPopen.instances = []
    kills = []
    monkeypatch.setattr(hard_stop.subprocess, "Popen", _HungPopen)
    monkeypatch.setattr(hard_stop, "_pid_alive",
                        lambda pid, started=None: pid == 5150 and started == 900.0)
    monkeypatch.setattr(hard_stop, "_kill_tree", kills.append)
    assert pushing._run(["git", "push", "origin", "main"]) == (-1, "")
    assert kills == [5150]
    assert _HungPopen.instances[0].kw["stdout"] is subprocess.PIPE


# --- doctor_checks --------------------------------------------------------------


def s(tmp_path):
    sd = tmp_path / "state"
    sd.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(state_dir=sd)


def test_no_streaks_no_findings(tmp_path):
    assert hard_stop.doctor_checks(s(tmp_path)) == []


def test_a_single_hard_stop_is_not_a_finding_yet(tmp_path):
    st = s(tmp_path)
    (st.state_dir / "levels.json").write_text(json.dumps(
        {"hard_stops": {"flow": {"streak": 1, "step": "watch",
                                 "at": NOW.isoformat()}}}), encoding="utf-8")
    assert hard_stop.doctor_checks(st) == []


def test_two_consecutive_hard_stops_is_a_finding(tmp_path):
    st = s(tmp_path)
    (st.state_dir / "levels.json").write_text(json.dumps(
        {"hard_stops": {"flow": {"streak": 2, "step": "watch",
                                 "at": NOW.isoformat()},
                        "attention": {"streak": 1, "step": "sweep",
                                      "at": NOW.isoformat()}}}),
        encoding="utf-8")
    assert hard_stop.doctor_checks(st) == [
        (False, "level flow hard-stopped twice at step watch")]


# --- WP3: escalation thresholds - streak 2 is the doctor row, 3+ is loud ---------


def test_a_streak_of_two_is_a_doctor_row_only_no_digest_line(tmp_path):
    st = s(tmp_path)
    (st.state_dir / "levels.json").write_text(json.dumps(
        {"hard_stops": {"flow": {"streak": 2, "step": "watch",
                                 "at": NOW.isoformat()}}}), encoding="utf-8")
    assert hard_stop.digest_lines(st) == []


def test_a_streak_of_three_gives_the_digest_line_naming_the_step(tmp_path):
    st = s(tmp_path)
    (st.state_dir / "levels.json").write_text(json.dumps(
        {"hard_stops": {"flow": {"streak": 3, "step": "watch",
                                 "at": NOW.isoformat(),
                                 "first_at": "2026-10-15T01:00:00"},
                        "attention": {"streak": 2, "step": "sweep",
                                      "at": NOW.isoformat()}}}),
        encoding="utf-8")
    assert hard_stop.digest_lines(st) == ["hard stops: flow x3 at watch"]
    line = hard_stop.escalation_line("flow", hard_stop.streaks(st)["flow"])
    assert "3 times in a row" in line and "watch" in line
    assert "since 2026-10-15" in line          # first_at survives on the record


def test_an_old_record_without_first_at_still_escalates(tmp_path):
    line = hard_stop.escalation_line(
        "flow", {"streak": 12, "step": "watch", "at": "2026-11-01T00:00:00"})
    assert "12 times in a row" in line and "since 2026-11-01" in line
    assert hard_stop.ESCALATE_AT == (3, 12, 48, 288)


# --- skipped passes: a level whose worker never returns ------------------------


def test_skipped_passes_surface_in_doctor_and_digest(tmp_path):
    """levels.json's "skipped" map ({level: {count, first_at, last_at}}) is the
    still-running skip ledger: one or two skips are a worker finishing late,
    SKIP_FINDING in a row is a level that will never run again unremarked."""
    st = s(tmp_path)
    (st.state_dir / "levels.json").write_text(json.dumps(
        {"skipped": {"flow": {"count": hard_stop.SKIP_FINDING,
                              "first_at": "2026-11-15T01:00:00",
                              "last_at": NOW.isoformat()},
                     "attention": {"count": 1,
                                   "first_at": NOW.isoformat(),
                                   "last_at": NOW.isoformat()}}}),
        encoding="utf-8")
    assert hard_stop.skipped(st)["flow"]["count"] == hard_stop.SKIP_FINDING
    assert hard_stop.doctor_checks(st) == [
        (False, f"level flow skipped {hard_stop.SKIP_FINDING} passes in a "
                "row - previous worker still running")]
    assert hard_stop.digest_lines(st) == [
        f"skipped: flow x{hard_stop.SKIP_FINDING} (worker still running)"]
    line = hard_stop.skip_escalation_line("flow", hard_stop.skipped(st)["flow"])
    assert "skipped 3 passes in a row" in line and "since 2026-11-15" in line
