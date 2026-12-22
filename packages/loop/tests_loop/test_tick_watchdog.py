"""tick_watchdog: the tick's own hard wall-clock budget, the step heartbeat it
writes, and the claim/lock release a hung holder needs before it exits.

No real sleeps, no real timers, no os._exit: every effect is a seam - the clock,
pid_alive and timer_factory are injected, and the tests call the recorded timer
fn themselves.
"""

import json
import os
import time
from types import SimpleNamespace

import pytest

from agentflow_loop import leases, tick_watchdog


@pytest.fixture(autouse=True)
def _no_active_watchdog():
    yield
    tick_watchdog._active = None       # a failed test must not leak heartbeats


def s(tmp_path, **kw):
    sd = tmp_path / "state"
    sd.mkdir(parents=True, exist_ok=True)
    base = dict(state_dir=sd, lock_file=sd / "tick.lock",
                pulse=SimpleNamespace(stale_lock_s=900, tick_hard_budget_s=600))
    base.update(kw)
    return SimpleNamespace(**base)


class FakeTimer:
    """threading.Timer's seam: records (interval, fn) and never fires - the
    test calls the recorded fn itself."""
    def __init__(self, interval, fn, made):
        self.interval, self.fn = interval, fn
        self.daemon = False
        self.started = False
        self.cancelled = False
        made.append(self)

    def start(self):
        self.started = True

    def cancel(self):
        self.cancelled = True


def fake_timers():
    made = []
    return made, lambda interval, fn: FakeTimer(interval, fn, made)


def _write_claims(state_dir, claims: dict) -> None:
    leases.claims_path(state_dir).write_text(json.dumps(claims), encoding="utf-8")


def _write_heartbeat(state_dir, step, step_started, beat_at, pid=1234) -> None:
    tick_watchdog.heartbeat_path(state_dir).write_text(
        json.dumps({"pid": pid, "step": step,
                    "step_started": step_started, "beat_at": beat_at}),
        encoding="utf-8")


def _write_lock(settings, pid=1234) -> None:
    settings.lock_file.write_text(json.dumps({"pid": pid, "started": 100.0}),
                                  encoding="utf-8")


# --- note_step / the heartbeat file -------------------------------------------


def test_note_step_needs_an_active_watchdog(tmp_path):
    settings = s(tmp_path)
    tick_watchdog.note_step("anything")
    assert not tick_watchdog.heartbeat_path(settings.state_dir).exists()


def test_start_writes_the_first_heartbeat(tmp_path):
    settings = s(tmp_path)
    _made, factory = fake_timers()
    wd = tick_watchdog.Watchdog(settings, hard_budget_s=0, timer_factory=factory,
                                clock=lambda: 1000.0, log=lambda line: None)
    wd.start()
    beat = tick_watchdog.read_heartbeat(settings.state_dir)
    assert beat["step"] == "tick start" and beat["pid"] == os.getpid()
    assert beat["step_started"] == 1000.0 and beat["beat_at"] == 1000.0
    wd.stop()


def test_same_step_moves_only_the_beat_a_new_one_moves_both(tmp_path):
    settings = s(tmp_path)
    wd = tick_watchdog.Watchdog(settings, hard_budget_s=0,
                                timer_factory=fake_timers()[1],
                                clock=lambda: 0.0, log=lambda line: None)
    wd.start()
    tick_watchdog.note_step("queue maintenance", clock=lambda: 2000.0)
    tick_watchdog.note_step("queue maintenance", clock=lambda: 2050.0)
    beat = tick_watchdog.read_heartbeat(settings.state_dir)
    assert beat["step_started"] == 2000.0 and beat["beat_at"] == 2050.0
    tick_watchdog.note_step("ports", clock=lambda: 2100.0)
    beat = tick_watchdog.read_heartbeat(settings.state_dir)
    assert beat["step"] == "ports" and beat["step_started"] == 2100.0
    wd.stop()


# --- release_holder_claims ------------------------------------------------------


def test_release_holder_claims_drops_only_the_holder(tmp_path):
    settings = s(tmp_path)
    now = time.time()
    _write_claims(settings.state_dir, {
        "directive:A.md": {"holder": "agentflow-tick", "expires_at": now + 300},
        # expired but still on disk: exactly what the hung tick left behind
        "directive:B.md": {"holder": "agentflow-tick", "expires_at": now - 300},
        "directive:C.md": {"holder": "robert-claude", "expires_at": now + 300},
        "controller:agentflow-controller": {"holder": "controller",
                                            "expires_at": now + 300},
    })
    removed = tick_watchdog.release_holder_claims(settings.state_dir)
    assert set(removed) == {"directive:A.md", "directive:B.md"}
    left = json.loads(leases.claims_path(settings.state_dir).read_text(encoding="utf-8"))
    assert set(left) == {"directive:C.md", "controller:agentflow-controller"}


def test_release_holder_claims_missing_or_corrupt_file(tmp_path):
    settings = s(tmp_path)
    assert tick_watchdog.release_holder_claims(settings.state_dir) == []
    leases.claims_path(settings.state_dir).write_text("not json{", encoding="utf-8")
    assert tick_watchdog.release_holder_claims(settings.state_dir) == []


# --- the Watchdog -----------------------------------------------------------------


def test_a_zero_budget_arms_nothing_but_still_heartbeats(tmp_path):
    settings = s(tmp_path)
    made, factory = fake_timers()
    wd = tick_watchdog.Watchdog(settings, hard_budget_s=0, timer_factory=factory,
                                clock=lambda: 0.0, log=lambda line: None)
    wd.start()
    assert made == []
    tick_watchdog.note_step("ports", clock=lambda: 5.0)
    assert tick_watchdog.read_heartbeat(settings.state_dir)["step"] == "ports"
    wd.stop()


def test_stop_cancels_the_timer_and_removes_the_heartbeat(tmp_path):
    settings = s(tmp_path)
    made, factory = fake_timers()
    wd = tick_watchdog.Watchdog(settings, hard_budget_s=600, timer_factory=factory,
                                clock=lambda: 0.0, log=lambda line: None)
    wd.start()
    assert made[0].daemon and made[0].started
    wd.stop()
    assert made[0].cancelled
    assert not tick_watchdog.heartbeat_path(settings.state_dir).exists()
    tick_watchdog.note_step("after stop")           # cleared: writes nothing
    assert not tick_watchdog.heartbeat_path(settings.state_dir).exists()


def test_the_watchdog_is_also_a_context_manager(tmp_path):
    settings = s(tmp_path)
    made, factory = fake_timers()
    with tick_watchdog.Watchdog(settings, hard_budget_s=600, timer_factory=factory,
                                clock=lambda: 0.0, log=lambda line: None):
        tick_watchdog.note_step("inside", clock=lambda: 1.0)
        assert tick_watchdog.read_heartbeat(settings.state_dir)["step"] == "inside"
    assert made[0].cancelled
    assert not tick_watchdog.heartbeat_path(settings.state_dir).exists()


def test_expire_logs_releases_claims_and_lock_then_exits(tmp_path):
    settings = s(tmp_path)
    now = time.time()
    _write_claims(settings.state_dir, {
        "directive:A.md": {"holder": "agentflow-tick", "expires_at": now + 300},
        "directive:C.md": {"holder": "other", "expires_at": now + 300},
    })
    _write_lock(settings, pid=os.getpid())      # expire frees only OUR lock
    made, factory = fake_timers()
    lines, exits, seen = [], [], {}

    def on_expire(msg):
        exits.append(msg)
        # state at the moment of exit proves claims and lock were freed FIRST
        seen["lock_gone"] = not settings.lock_file.exists()
        left = json.loads(leases.claims_path(settings.state_dir).read_text(
            encoding="utf-8"))
        seen["claims_left"] = set(left)

    wd = tick_watchdog.Watchdog(settings, hard_budget_s=600, on_expire=on_expire,
                                timer_factory=factory, clock=lambda: now,
                                log=lines.append)
    wd.start()
    assert len(made) == 1 and made[0].interval == 600 and made[0].daemon
    tick_watchdog.note_step("queue maintenance", clock=lambda: now - 700)
    made[0].fn()                                    # the timer firing, on demand
    assert lines == ["tick hung 700s in step queue maintenance"]
    assert exits == ["tick hung 700s in step queue maintenance"]
    assert seen["lock_gone"] and seen["claims_left"] == {"directive:C.md"}


def test_expire_still_frees_the_lock_when_claims_release_fails(tmp_path, monkeypatch):
    settings = s(tmp_path)
    _write_lock(settings, pid=os.getpid())
    made, factory = fake_timers()
    exits = []

    def boom(*a, **k):
        raise OSError("claims unreadable")

    monkeypatch.setattr(tick_watchdog, "release_holder_claims", boom)
    wd = tick_watchdog.Watchdog(settings, hard_budget_s=600,
                                on_expire=exits.append, timer_factory=factory,
                                clock=lambda: 0.0, log=lambda line: None)
    wd.start()
    _write_heartbeat(settings.state_dir, "tick start", -700, -700,
                     pid=os.getpid())             # silent past the budget: expire
    made[0].fn()
    assert not settings.lock_file.exists()
    assert exits == ["tick hung 700s in step tick start"]


def test_a_fresh_own_beat_rearms_the_timer_instead_of_expiring(tmp_path):
    """The budget is progress-based: a timer firing while the heartbeat is
    still inside the budget re-arms for the remainder - a healthy headless run
    longer than the armed interval is never killed on the clock."""
    settings = s(tmp_path)
    now = time.time()
    clock = {"t": now}
    made, factory = fake_timers()
    exits = []
    wd = tick_watchdog.Watchdog(settings, hard_budget_s=600, on_expire=exits.append,
                                timer_factory=factory, clock=lambda: clock["t"],
                                log=lambda line: None)
    wd.start()
    # A beat 100 s ago on a step that started 300 s in: 500 s of budget remain.
    _write_heartbeat(settings.state_dir, "headless X", now - 300, now - 100,
                     pid=os.getpid())
    made[0].fn()
    assert exits == []
    assert len(made) == 2 and made[1].interval == pytest.approx(500.0)
    assert made[1].daemon and made[1].started
    # silence that outlives the budget: the re-armed timer expires for real
    clock["t"] = now + 701              # the same beat is 801 s old now
    made[1].fn()
    assert exits == ["tick hung 1001s in step headless X"]
    wd.stop()


def test_a_fresh_beat_by_another_pid_is_not_progress(tmp_path):
    """After a takeover the NEW tick writes fresh heartbeats; the OLD tick's
    timer must not read them as its own progress and stay alive forever."""
    settings = s(tmp_path)
    now = time.time()
    made, factory = fake_timers()
    exits = []
    wd = tick_watchdog.Watchdog(settings, hard_budget_s=600, on_expire=exits.append,
                                timer_factory=factory, clock=lambda: now,
                                log=lambda line: None)
    wd.start()
    _write_heartbeat(settings.state_dir, "queue row B.md", now - 400, now - 30,
                     pid=9999)          # the replacement tick's beat, not ours
    made[0].fn()
    assert exits == ["tick hung 400s in step queue row B.md"]
    assert len(made) == 1                                   # no re-arm
    wd.stop()


def test_a_timer_firing_after_stop_is_inert(tmp_path):
    """A stopped watchdog's pending timer must not fire into a clean exit."""
    settings = s(tmp_path)
    made, factory = fake_timers()
    exits = []
    wd = tick_watchdog.Watchdog(settings, hard_budget_s=600, on_expire=exits.append,
                                timer_factory=factory, clock=lambda: 0.0,
                                log=lambda line: None)
    wd.start()
    wd.stop()
    made[0].fn()
    assert exits == []


def test_expire_with_a_foreign_lock_releases_nothing(tmp_path):
    """After a takeover the lock records the NEW tick's pid: the old tick's
    firing watchdog leaves the lock AND the holder-name claims alone and only
    exits - claims have no per-pid granularity, so the gate is the lock's
    recorded pid."""
    settings = s(tmp_path)
    now = time.time()
    _write_lock(settings)                   # pid 1234 - the replacement, not us
    _write_claims(settings.state_dir, {
        "directive:A.md": {"holder": "agentflow-tick", "expires_at": now + 300},
    })
    made, factory = fake_timers()
    exits = []
    wd = tick_watchdog.Watchdog(settings, hard_budget_s=600, on_expire=exits.append,
                                timer_factory=factory, clock=lambda: now,
                                log=lambda line: None)
    wd.start()
    tick_watchdog.note_step("queue maintenance", clock=lambda: now - 700)
    made[0].fn()
    assert exits == ["tick hung 700s in step queue maintenance"]
    assert settings.lock_file.exists()                      # the new tick's lock
    left = json.loads(leases.claims_path(settings.state_dir).read_text(
        encoding="utf-8"))
    assert "directive:A.md" in left                          # its claims too
    wd.stop()


# --- take_hung_lock: the pulse-side takeover, heartbeat-gated -----------------------


def test_takeover_refuses_a_live_holder_whose_beat_is_fresh(tmp_path):
    """A lock older than the stale threshold whose holder is alive and beating
    inside its budget is a PROGRESSING tick - the pulse leaves the lock alone."""
    settings = s(tmp_path)
    now = time.time()
    _write_lock(settings)                                   # pid 1234
    os.utime(settings.lock_file, (now - 1200, now - 1200))  # past the age rule
    _write_heartbeat(settings.state_dir, "headless X", now - 1200, now - 30,
                     pid=1234)
    taken = tick_watchdog.take_hung_lock(settings, now=now,
                                       pid_alive=lambda *a: True)
    assert taken is None and settings.lock_file.exists()


def test_takeover_drops_a_live_holder_whose_beat_went_stale(tmp_path):
    """The same live lock, but silent past the watchdog budget (600 s in this
    fixture): the holder's own watchdog should already have fired - the pulse
    takes it."""
    settings = s(tmp_path)
    now = time.time()
    _write_lock(settings)
    os.utime(settings.lock_file, (now - 1200, now - 1200))
    _write_heartbeat(settings.state_dir, "queue maintenance", now - 1200,
                     now - 700, pid=1234)
    taken = tick_watchdog.take_hung_lock(settings, now=now,
                                       pid_alive=lambda *a: True)
    assert taken and "1234" in taken and not settings.lock_file.exists()


def test_a_fresh_beat_never_saves_a_dead_holder(tmp_path):
    """The veto needs the pid alive too: a fresh-looking heartbeat file left
    behind by a dead tick does not block the takeover."""
    settings = s(tmp_path)
    now = time.time()
    _write_lock(settings)
    os.utime(settings.lock_file, (now - 1200, now - 1200))
    _write_heartbeat(settings.state_dir, "headless X", now - 1200, now - 30,
                     pid=1234)
    taken = tick_watchdog.take_hung_lock(settings, now=now,
                                       pid_alive=lambda *a: False)
    assert taken and "pid 1234" in taken and not settings.lock_file.exists()


def test_another_pids_beat_is_no_veto(tmp_path):
    """Only the lock holder's own beats veto: a heartbeat recorded under a
    different pid (a leftover file, or the replacement tick's) is ignored."""
    settings = s(tmp_path)
    now = time.time()
    _write_lock(settings)                                   # lock: pid 1234
    os.utime(settings.lock_file, (now - 1200, now - 1200))
    _write_heartbeat(settings.state_dir, "tick start", now - 60, now - 30,
                     pid=9999)                              # beat: someone else's
    taken = tick_watchdog.take_hung_lock(settings, now=now,
                                       pid_alive=lambda *a: True)
    assert taken is not None and not settings.lock_file.exists()


def test_a_live_lane_run_vetoes_the_takeover(tmp_path):
    """Verify_Lane_Tick_Budget: the lane beats once at entry, so a stale
    heartbeat alone must not hand tick.lock to the next pulse mid-suite - a
    `started` marker this pid wrote, still inside its own (larger) budget,
    is the progressing proof take_hung_lock honors."""
    from agentflow_loop import verify_lane_started
    settings = s(tmp_path)
    now = time.time()
    _write_lock(settings)                                   # pid 1234
    os.utime(settings.lock_file, (now - 1200, now - 1200))
    _write_heartbeat(settings.state_dir, "verify lane", now - 1200,
                     now - 700, pid=1234)                   # beat stale > 600 s
    marker = verify_lane_started.path_for(settings.state_dir, "work", "feat",
                                          "a" * 40)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"pid": 1234, "limit_s": 7200, "at": now}),
                      encoding="utf-8")
    taken = tick_watchdog.take_hung_lock(settings, now=now,
                                       pid_alive=lambda *a: True)
    assert taken is None and settings.lock_file.exists()
    # The veto is the marker's own bound: past limit + grace it stops
    # counting and the ordinary stale-lock rule takes over.
    marker.write_text(json.dumps({"pid": 1234, "limit_s": 10,
                                  "at": now - 100000}), encoding="utf-8")
    taken = tick_watchdog.take_hung_lock(settings, now=now,
                                       pid_alive=lambda *a: True)
    assert taken is not None and not settings.lock_file.exists()


def test_another_pids_lane_marker_is_no_veto(tmp_path):
    """The lane exemption is pid-scoped like the heartbeat veto: a marker a
    different (dead or foreign) process wrote never protects this holder."""
    from agentflow_loop import verify_lane_started
    settings = s(tmp_path)
    now = time.time()
    _write_lock(settings)                                   # lock: pid 1234
    os.utime(settings.lock_file, (now - 1200, now - 1200))
    _write_heartbeat(settings.state_dir, "verify lane", now - 1200,
                     now - 700, pid=1234)
    marker = verify_lane_started.path_for(settings.state_dir, "work", "feat",
                                          "a" * 40)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"pid": 9999, "limit_s": 7200, "at": now}),
                      encoding="utf-8")
    taken = tick_watchdog.take_hung_lock(settings, now=now,
                                       pid_alive=lambda *a: True)
    assert taken is not None and not settings.lock_file.exists()


# --- takeover_after_s -------------------------------------------------------------


def test_takeover_after_s_is_the_smaller_of_stale_and_hard(tmp_path):
    assert tick_watchdog.takeover_after_s(s(tmp_path)) == 600
    tighter = s(tmp_path, pulse=SimpleNamespace(stale_lock_s=300,
                                                tick_hard_budget_s=600))
    assert tick_watchdog.takeover_after_s(tighter) == 300
    # default hard budget (2400) sits above stale_lock_s: the two thresholds
    # agree at 900, the same age acquire_lock's stale rule uses
    assert tick_watchdog.takeover_after_s(SimpleNamespace()) == 900


def test_takeover_after_s_non_positive_falls_back(tmp_path):
    zeroed = s(tmp_path, pulse=SimpleNamespace(stale_lock_s=900, tick_hard_budget_s=0))
    assert tick_watchdog.takeover_after_s(zeroed) == 900        # 0 = watchdog off
    negative = s(tmp_path, pulse=SimpleNamespace(stale_lock_s=-5,
                                                 tick_hard_budget_s=600))
    assert tick_watchdog.takeover_after_s(negative) == 600


# --- hung_tick_report / hang_checks -----------------------------------------------


def test_hung_tick_report_names_the_old_step(tmp_path):
    settings = s(tmp_path)
    now = time.time()
    _write_lock(settings)
    _write_heartbeat(settings.state_dir, "queue maintenance", now - 700, now - 700)
    report = tick_watchdog.hung_tick_report(settings, now=now, pid_alive=lambda *a: True)
    assert report == "tick hung 700s in step queue maintenance"


def test_a_fresh_beat_is_slow_but_progressing(tmp_path):
    settings = s(tmp_path)
    now = time.time()
    _write_lock(settings)
    _write_heartbeat(settings.state_dir, "queue maintenance", now - 700, now - 5)
    assert tick_watchdog.hung_tick_report(
        settings, now=now, pid_alive=lambda *a: True) is None


def test_a_dead_holder_is_the_takeovers_problem(tmp_path):
    settings = s(tmp_path)
    now = time.time()
    _write_lock(settings)
    _write_heartbeat(settings.state_dir, "queue maintenance", now - 700, now - 700)
    assert tick_watchdog.hung_tick_report(
        settings, now=now, pid_alive=lambda *a: False) is None


def test_no_lock_no_report(tmp_path):
    settings = s(tmp_path)
    assert tick_watchdog.hung_tick_report(settings, pid_alive=lambda *a: True) is None


def test_no_heartbeat_measures_from_the_lock_mtime(tmp_path):
    settings = s(tmp_path)
    now = time.time()
    _write_lock(settings)
    os.utime(settings.lock_file, (now - 800, now - 800))
    report = tick_watchdog.hung_tick_report(settings, now=now, pid_alive=lambda *a: True)
    assert report == "tick hung 800s in step unknown"


def test_hang_checks_wraps_the_report(tmp_path):
    settings = s(tmp_path)
    assert tick_watchdog.hang_checks(settings, pid_alive=lambda *a: True) == []
    now = time.time()
    _write_lock(settings)
    _write_heartbeat(settings.state_dir, "queue maintenance", now - 700, now - 700)
    assert tick_watchdog.hang_checks(settings, now=now, pid_alive=lambda *a: True) == [
        (False, "tick hung 700s in step queue maintenance")]


# --- WP3: repeated hangs surface their count --------------------------------------


def test_the_doctor_row_names_the_repeat_count_at_three(tmp_path):
    """_record_hang (called by _expire before the exit) counts repeats per step;
    the row says 'xN repeats' once the same step has hung HANG_REPORT_AT times."""
    settings = s(tmp_path)
    now = time.time()
    _write_lock(settings)
    _write_heartbeat(settings.state_dir, "janitor pass", now - 700, now - 700)
    for _ in range(2):
        tick_watchdog._record_hang(settings, "janitor pass")
    report = tick_watchdog.hung_tick_report(settings, now=now,
                                            pid_alive=lambda *a: True)
    assert "repeats" not in report                     # under the threshold: plain
    tick_watchdog._record_hang(settings, "janitor pass")
    report = tick_watchdog.hung_tick_report(settings, now=now,
                                            pid_alive=lambda *a: True)
    assert "x3 repeats" in report
    # a different step restarts the count
    tick_watchdog._record_hang(settings, "queue row B.md")
    assert tick_watchdog._hang_streak(settings.state_dir, "janitor pass") == 0


# --- last_step_line: the takeover/reap suffix -------------------------------------


def test_last_step_line_names_the_step_and_its_age(tmp_path):
    """The suffix the takeover and liveness-reap log lines append: WHERE the
    hung tick last checked in and how long that step has run."""
    settings = s(tmp_path)
    now = time.time()
    _write_heartbeat(settings.state_dir, "queue scan", now - 742, now - 700)
    assert tick_watchdog.last_step_line(settings.state_dir, now=now) == \
        "last step 'queue scan' at 742s"


def test_last_step_line_is_none_without_a_heartbeat(tmp_path):
    settings = s(tmp_path)
    assert tick_watchdog.last_step_line(settings.state_dir) is None
    tick_watchdog.heartbeat_path(settings.state_dir).write_text(
        "{not json", encoding="utf-8")
    assert tick_watchdog.last_step_line(settings.state_dir) is None


def test_last_step_line_never_misattributes_another_pids_beat(tmp_path):
    """The reap passes the pid it just ended: a heartbeat left by a different
    pid is not that process's last step."""
    settings = s(tmp_path)
    now = time.time()
    _write_heartbeat(settings.state_dir, "headless X", now - 100, now - 5,
                     pid=9999)
    assert tick_watchdog.last_step_line(
        settings.state_dir, now=now, pid=1234) is None
    assert tick_watchdog.last_step_line(
        settings.state_dir, now=now, pid=9999) == "last step 'headless X' at 100s"


def test_last_step_line_still_names_the_step_without_a_usable_start(tmp_path):
    settings = s(tmp_path)
    tick_watchdog.heartbeat_path(settings.state_dir).write_text(
        json.dumps({"pid": 1234, "step": "ports", "beat_at": time.time()}),
        encoding="utf-8")
    assert tick_watchdog.last_step_line(settings.state_dir) == "last step 'ports'"
