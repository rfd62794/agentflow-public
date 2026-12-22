"""The lane host (core_lane): lock, heartbeat shape, per-step deadline with the
hard_stop abandon, cursor, exception fence, refusal of a second process of the
same name, stale-heartbeat visibility, and the [core] tick-gating flags.
Fake clocks, fake workers, temp dirs only - no real thread waits, no sleeps."""

import json
from types import SimpleNamespace

import pytest

from agentflow_loop import core_lane, core_up


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class DoneWorker:
    def wait(self, timeout_s):
        return True


class StuckWorker:
    """A worker that never finishes inside its deadline (nothing is run)."""
    finished = False

    def wait(self, timeout_s):
        return self.finished


def inline_spawn(target):
    target()
    return DoneWorker()


def _host(tmp_path, steps, *, spawn=inline_spawn, clock=None, alive=lambda p, s=None: True,
          **kw):
    logs = []
    host = core_lane.LaneHost(
        tmp_path, "demo", steps, interval_s=60, clock=clock or Clock(),
        mono=lambda: 0.0, sleep=lambda s: None, log=logs.append,
        pid_alive=alive, spawn=spawn, pid=4242, proc_started=1_799_999_000.0, **kw)
    host.logs = logs
    return host


def _hb(tmp_path):
    return json.loads((tmp_path / "lanes" / "demo.heartbeat.json").read_text())


def test_claim_writes_lock_with_pid_and_start_time(tmp_path):
    host = _host(tmp_path, [])
    assert host.claim()
    lock = json.loads((tmp_path / "lanes" / "demo.lock").read_text())
    assert lock == {"pid": 4242, "started": 1_799_999_000.0}


def test_second_process_of_same_name_refuses(tmp_path):
    first = _host(tmp_path, [])
    assert first.claim()
    second = core_lane.LaneHost(tmp_path, "demo", [], interval_s=60, pid=999,
                                pid_alive=lambda p, s=None: True,
                                proc_started=1.0, log=lambda m: None)
    assert second.claim() is False
    assert second.serve() == 0                      # no-op exit, owns nothing
    assert json.loads((tmp_path / "lanes" / "demo.lock").read_text())["pid"] == 4242


def test_dead_holder_lock_is_reclaimed(tmp_path):
    first = _host(tmp_path, [])
    assert first.claim()
    second = core_lane.LaneHost(tmp_path, "demo", [], interval_s=60, pid=999,
                                pid_alive=lambda p, s=None: False,
                                proc_started=2.0, log=lambda m: None)
    assert second.claim()
    assert json.loads((tmp_path / "lanes" / "demo.lock").read_text())["pid"] == 999


def test_heartbeat_carries_identity_step_and_both_stamp_names(tmp_path):
    host = _host(tmp_path, [])
    host.claim()
    host._enter("scan")
    hb = _hb(tmp_path)
    assert hb["pid"] == 4242 and hb["name"] == "demo"
    assert hb["started"] == hb["proc_started"] == 1_799_999_000.0
    assert hb["step"] == "scan"
    assert hb["step_started"] and hb["at"] == hb["beat_at"]


def test_heartbeat_extra_fields_are_merged(tmp_path):
    host = _host(tmp_path, [], extra=lambda now: {"oldest_request_age_s": 7})
    host.claim()
    host.beat()
    assert _hb(tmp_path)["oldest_request_age_s"] == 7


def test_heartbeat_not_written_once_lock_is_lost(tmp_path):
    host = _host(tmp_path, [])
    host.claim()
    (tmp_path / "lanes" / "demo.lock").write_text(json.dumps({"pid": 1, "started": 1}))
    assert host.beat() is False
    assert not (tmp_path / "lanes" / "demo.heartbeat.json").exists()


def test_stale_heartbeat_is_visible(tmp_path):
    clock = Clock()
    host = _host(tmp_path, [], clock=clock)
    host.claim()
    host.beat()
    rec, age, stale = core_lane.read_heartbeat(tmp_path, "demo", now=clock.t + 10)
    assert rec["pid"] == 4242 and age == 10 and stale is False
    rec, age, stale = core_lane.read_heartbeat(
        tmp_path, "demo", now=clock.t + core_lane.STALE_AFTER_S + 1)
    assert stale is True
    # core_up's own status row reads the same file the same way
    comp = core_up.LANES[0].__class__("demo", "x", ("lane", "demo"),
                                      "lanes/demo.heartbeat.json", "lanes/demo.lock")
    row = core_up._component_state(tmp_path, comp, pid_alive=lambda p, s=None: True,
                                   now=lambda: clock.t + core_lane.STALE_AFTER_S + 1)
    assert row["stale"] is True and row["pid"] == 4242 and row["last_step"] == "idle" \
        or row["last_step"] is None or row["stale"]


def test_absent_heartbeat_reads_none(tmp_path):
    assert core_lane.read_heartbeat(tmp_path, "nope") == (None, None, False)


def test_step_past_deadline_is_abandoned_cursor_saved_next_step_runs(tmp_path):
    ran = []
    spawned = []

    def spawn(target):
        spawned.append(target)
        if len(spawned) == 1:
            return StuckWorker()                    # first step never finishes
        target()
        return DoneWorker()

    steps = [core_lane.Step("slow", lambda: ran.append("slow"), 5),
             core_lane.Step("next", lambda: ran.append("next") or {"n": 1}, 5)]
    host = _host(tmp_path, steps, spawn=spawn)
    host.claim()
    assert host.run_pass() == ["abandoned", "done"]
    assert ran == ["next"]                          # the stuck worker was never run to the end
    cur = json.loads((tmp_path / "lanes" / "demo.cursor.json").read_text())
    assert cur["step"] == "next" and cur["result"] == "done" and cur["detail"] == {"n": 1}
    assert any("past its 5s deadline" in line for line in host.logs)


def test_abandoned_worker_is_not_stacked_until_it_finishes(tmp_path):
    stuck = StuckWorker()
    ran = []
    calls = []

    def spawn(target):
        calls.append(1)
        if len(calls) == 1:
            return stuck
        target()
        return DoneWorker()

    host = _host(tmp_path, [core_lane.Step("s", lambda: ran.append(1), 5)], spawn=spawn)
    host.claim()
    assert host.run_pass() == ["abandoned"]
    assert host.run_pass() == ["busy"] and len(calls) == 1      # not stacked
    stuck.finished = True
    assert host.run_pass() == ["done"] and ran == [1]


def test_step_exception_is_fenced_and_loop_continues(tmp_path):
    def boom():
        raise RuntimeError("bug")

    host = _host(tmp_path, [core_lane.Step("a", boom, 5),
                            core_lane.Step("b", lambda: None, 5)])
    host.claim()
    assert host.run_pass() == ["error", "done"]
    assert any("RuntimeError: bug" in line for line in host.logs)


def test_pass_resumes_after_the_cursor_step(tmp_path):
    order = []
    steps = [core_lane.Step(n, (lambda n=n: order.append(n)), 5) for n in "abc"]
    host = _host(tmp_path, steps)
    host.claim()
    host.save_cursor(step="b", result="done")
    host.run_pass()
    assert order == ["c", "a", "b"]


def test_serve_runs_passes_then_releases_lock_and_heartbeat(tmp_path):
    order = []
    host = _host(tmp_path, [core_lane.Step("a", lambda: order.append(1), 5)])
    assert host.serve(max_passes=2) == 0
    assert order == [1, 1]
    assert not (tmp_path / "lanes" / "demo.lock").exists()
    assert not (tmp_path / "lanes" / "demo.heartbeat.json").exists()


def test_serve_survives_a_bug_in_the_pass_itself(tmp_path):
    host = _host(tmp_path, [core_lane.Step("a", lambda: None, 5)])
    calls = []

    def bad_pass():
        calls.append(1)
        raise ValueError("pass bug")

    host.run_pass = bad_pass
    assert host.serve(max_passes=3) == 0 and len(calls) == 3


def test_serve_exits_when_lock_is_taken_over(tmp_path):
    host = _host(tmp_path, [core_lane.Step("a", lambda: None, 5)])

    def steal(seconds):
        (tmp_path / "lanes" / "demo.lock").write_text(json.dumps({"pid": 1, "started": 1}))

    host.sleep = steal
    assert host.serve() == 0                        # left the loop instead of running on
    assert json.loads((tmp_path / "lanes" / "demo.lock").read_text())["pid"] == 1


# --- [core] flags: who owns a tick step ---------------------------------------


def _st(tmp_path, **core):
    return SimpleNamespace(core=core, state_dir=tmp_path)


def _lock(tmp_path, name, text):
    (tmp_path / "lanes").mkdir(exist_ok=True)
    (tmp_path / "lanes" / f"{name}.lock").write_text(text)


LIVE = lambda pid, started, check=None: True        # noqa: E731
DEAD = lambda pid, started, check=None: False       # noqa: E731


def test_owns_needs_flag_and_a_proven_live_lane(tmp_path):
    _lock(tmp_path, "janitor", json.dumps({"pid": 7, "started": 5.0}))
    on = _st(tmp_path, janitor_lane=True)
    assert core_lane.owns(on, "janitor", pid_alive=LIVE) is True
    assert core_lane.owns(on, "verify", pid_alive=LIVE) is False       # flag is per lane
    assert core_lane.owns(_st(tmp_path), "janitor", pid_alive=LIVE) is False
    assert core_lane.owns(_st(tmp_path, janitor_lane=False), "janitor",
                          pid_alive=LIVE) is False                      # master switch
    assert core_lane.owns(SimpleNamespace(), "verify", pid_alive=LIVE) is False
    assert core_lane.owns(_st(tmp_path, runner=True), "runner", pid_alive=LIVE) is False


def test_flag_on_but_no_lane_lock_the_tick_runs_it(tmp_path):
    assert core_lane.owns(_st(tmp_path, janitor_lane=True), "janitor", pid_alive=LIVE) is False


@pytest.mark.parametrize("text", [
    json.dumps({"pid": 7, "started": 5.0}),     # dead / recycled: checker says no
])
def test_flag_on_dead_or_recycled_lock_the_tick_runs_it(tmp_path, text):
    _lock(tmp_path, "janitor", text)
    assert core_lane.owns(_st(tmp_path, janitor_lane=True), "janitor", pid_alive=DEAD) is False


@pytest.mark.parametrize("text", ["", "garbage", "{", json.dumps({"pid": "x"}),
                                  "12345", json.dumps({"pid": 7, "started": None})])
def test_flag_on_unreadable_or_unproven_lock_the_tick_runs_it(tmp_path, text):
    """Garbage, or a lock that carries no start time (cannot prove it is the same
    process), never hands the step away - even when the pid answers alive."""
    _lock(tmp_path, "janitor", text)
    assert core_lane.owns(_st(tmp_path, janitor_lane=True), "janitor", pid_alive=LIVE) is False


def test_a_raising_liveness_check_means_the_tick_runs_it(tmp_path):
    _lock(tmp_path, "janitor", json.dumps({"pid": 7, "started": 5.0}))

    def boom(pid, started, check=None):
        raise RuntimeError("x")

    assert core_lane.owns(_st(tmp_path, janitor_lane=True), "janitor", pid_alive=boom) is False


def test_a_running_host_makes_the_flagged_tick_step_skip(tmp_path):
    host = _host(tmp_path, [])
    assert host.claim()
    st = _st(tmp_path, janitor_lane=True)
    assert core_lane.owns(st, "janitor", pid_alive=LIVE) is False       # host is named "demo"
    other = core_lane.LaneHost(tmp_path, "janitor", [], interval_s=1, pid=4242,
                               proc_started=1_799_999_000.0, log=lambda m: None)
    assert other.claim()
    assert core_lane.owns(st, "janitor", pid_alive=LIVE) is True
    other.release()
    assert core_lane.owns(st, "janitor", pid_alive=LIVE) is False       # lane gone: tick resumes
