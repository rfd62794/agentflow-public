import json
import os
import threading
import time
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from agentflow_loop import accounts, accounts_stamp, board, config, hard_stop, levels, power, state as st, tick, tick_watchdog

NOW = datetime(2026, 9, 21, 10, 0)


@pytest.fixture(autouse=True)
def _no_live_workers():
    """_LIVE_WORKERS is module-global by design (it outlives the run() call
    that spawned the worker), so tests must not inherit one another's fakes -
    a done=False _Waiter probes 'alive' forever and would skip every later
    pass on that level."""
    levels._LIVE_WORKERS.clear()
    yield
    levels._LIVE_WORKERS.clear()


@pytest.fixture(autouse=True)
def _no_abandoned_account_check():
    """accounts_stamp._abandoned is module-global too: a test whose account check
    is abandoned at its budget (a done=False fake worker) would otherwise make every
    later refresh answer 'previous check still running'."""
    accounts_stamp.reset()
    yield
    accounts_stamp.reset()


@pytest.fixture(autouse=True)
def _no_real_account_check(monkeypatch):
    """flow()'s gate refreshes a missing or near-expiry accounts-ok stamp in every
    power mode (accounts_stamp), so no real account CLI may run. The fixed verdict
    is a failed check, so the gate skips; tests of the refresh patch their own."""
    monkeypatch.setattr(accounts, "check_all", lambda settings: [
        accounts.AccountCheck(True, "claude", "ok"),
        accounts.AccountCheck(False, "devin", "not signed in")])


def s(tmp_path, pulse=None, **kw):
    sd = tmp_path / "state"
    base = dict(workspace=tmp_path / "ws", state_dir=sd,
                log_file=sd / "agentflow.log", lock_file=sd / "tick.lock",
                protected=frozenset(), pulse=pulse or config.Pulse(),
                board_file=None)
    base.update(kw)
    return SimpleNamespace(**base)


class Notes:
    def __init__(self):
        self.lines = []
    def notify(self, text, *, urgent=False):
        self.lines.append(text)
        return "sent"


def fake_deps(directives=None):
    return SimpleNamespace(
        directives=lambda: list(directives or []), last_runs=lambda: {},
        pid_alive=lambda pid: False, diagnose_run=lambda repo, file, path: None,
        set_status=lambda *a, **k: {}, redispatch=lambda repo, file: {})


def seams(**kw):
    """Every seam a level can touch, defaulted to something harmless."""
    base = dict(
        task_state=lambda name: "Running",
        start_task=lambda name: True,
        port_open=lambda port: True,
        spawn_tick=lambda: None,
        deps=lambda settings: fake_deps(),
        notifier=lambda settings: Notes(),
        enough_ram=lambda settings: (True, ""),
        snapshot=lambda settings, now: None,
        watch=lambda settings, notifier: {"watched": True},
        devin=lambda exe, *a: (0, "You are already on the latest version."),
        ps=lambda command: (0, ""),
        last_runs=lambda: {},
        pid_alive=lambda pid: False,
        canonical_remote=lambda repo: "origin",
    )
    base.update(kw)
    return SimpleNamespace(**base)


def accounts_ok(st_, when=NOW):
    st_.state_dir.mkdir(parents=True, exist_ok=True)
    (st_.state_dir / "accounts-ok").write_text(when.isoformat(), encoding="utf-8")


# --- due / schedule -----------------------------------------------------------


def test_a_never_run_level_is_due(tmp_path):
    st_ = s(tmp_path, pulse=config.Pulse(levels=("liveness", "flow")))
    assert levels.due(st_, {}, NOW) == ["liveness", "flow"]


def test_a_disabled_level_is_never_due(tmp_path):
    st_ = s(tmp_path, pulse=config.Pulse(levels=("flow",)))
    past = {"next": {"liveness": "2000-01-01T00:00:00", "flow": "2000-01-01T00:00:00"}}
    assert levels.due(st_, past, NOW) == ["flow"]


def test_a_scheduled_level_is_not_due_until_its_time(tmp_path):
    st_ = s(tmp_path)
    state = {"next": {"flow": (NOW + timedelta(minutes=4)).isoformat()}}
    assert levels.due(st_, state, NOW) == []
    assert levels.due(st_, state, NOW + timedelta(minutes=5)) == ["flow"]


def test_due_comes_back_in_levels_order_not_config_order(tmp_path):
    st_ = s(tmp_path, pulse=config.Pulse(levels=("full", "liveness")))
    assert levels.due(st_, {}, NOW) == ["liveness", "full"]


# --- the power overlay: a mode dims the pulse without editing config ----------


def test_low_leaves_only_liveness_due(tmp_path):
    st_ = s(tmp_path, pulse=config.Pulse(levels=("liveness", "flow", "attention")))
    power.set_mode(st_, "low", now=NOW)
    assert levels.due(st_, {}, NOW) == ["liveness"]


def test_paused_makes_nothing_due(tmp_path):
    st_ = s(tmp_path)
    power.set_mode(st_, "paused", now=NOW)
    assert levels.due(st_, {}, NOW) == []


def test_full_restores_every_configured_level(tmp_path):
    st_ = s(tmp_path, pulse=config.Pulse(levels=("liveness", "flow")))
    power.set_mode(st_, "full", now=NOW)
    assert levels.due(st_, {}, NOW) == ["liveness", "flow"]


def test_a_mode_that_expired_applies_no_overlay(tmp_path):
    st_ = s(tmp_path)
    power.set_mode(st_, "paused", for_=timedelta(minutes=5), now=NOW - timedelta(hours=1))
    assert levels.due(st_, {}, NOW) == ["flow"]         # the configured set, untouched


def test_liveness_logs_the_active_mode(tmp_path):
    st_ = s(tmp_path)
    st_.state_dir.mkdir(parents=True, exist_ok=True)
    levels.liveness(st_, {}, NOW, seams())
    assert not st_.log_file.exists()                 # `normal` adds no line
    power.set_mode(st_, "low", now=NOW)
    levels.liveness(st_, {}, NOW, seams())
    assert "liveness: power=low" in st_.log_file.read_text(encoding="utf-8")


def test_schedule_uses_the_injected_rand_within_the_range(tmp_path):
    st_ = s(tmp_path, pulse=config.Pulse(flow_minutes=(3, 5)))
    seen, state = [], {}
    levels.schedule(st_, state, "flow", NOW, rand=lambda lo, hi: seen.append((lo, hi)) or hi)
    assert seen == [(3, 5)]
    assert datetime.fromisoformat(state["next"]["flow"]) == NOW + timedelta(minutes=5)


# --- run ----------------------------------------------------------------------


def test_run_runs_due_levels_and_reschedules_them(tmp_path):
    st_ = s(tmp_path, pulse=config.Pulse(levels=("flow", "full")))
    calls = []
    sm = seams(watch=lambda s_, n: {"w": 1}, spawn_tick=lambda: calls.append("spawn"))
    out = levels.run(st_, NOW, seams=sm)
    assert out["ran"] == ["flow", "full"] and out["full"] == {"spawned": True}
    assert calls == ["spawn"]
    state = json.loads((st_.state_dir / "levels.json").read_text(encoding="utf-8"))
    assert set(state["next"]) == {"flow", "full"}


def test_one_level_raising_does_not_stop_the_next(tmp_path):
    st_ = s(tmp_path, pulse=config.Pulse(levels=("flow", "full")))
    calls = []

    def boom(settings, notifier):
        raise RuntimeError("watch exploded")

    out = levels.run(st_, NOW, seams=seams(watch=boom, spawn_tick=lambda: calls.append(1)))
    # watch is tier 2: its crash is a recorded step error and a closed queue
    # lane, never a lost level - and the next level still runs.
    assert out["flow"]["watch"] == {"error": "watch exploded"}
    assert "did not complete" in out["flow"]["skipped"]
    assert out["full"] == {"spawned": True} and calls == [1]
    state = json.loads((st_.state_dir / "levels.json").read_text(encoding="utf-8"))
    assert "flow" in state["next"] and "full" in state["next"]     # rescheduled despite the error


def test_a_corrupt_state_file_is_treated_as_empty(tmp_path):
    st_ = s(tmp_path)
    st_.state_dir.mkdir(parents=True, exist_ok=True)
    (st_.state_dir / "levels.json").write_text("{not json", encoding="utf-8")
    out = levels.run(st_, NOW, seams=seams())
    assert out["ran"] == ["flow"] and "skipped" in out["flow"]     # no accounts-ok yet


def test_the_update_debounce_state_survives_a_reload(tmp_path):
    """levels._load must carry the "update" dict: devin_cli's devin_checked_at /
    devin_install_failed_at live there, and dropping them on every reload made a
    six-hour throttle behave like a two-minute one (the 2026-09-25 storm)."""
    st_ = s(tmp_path, pulse=config.Pulse(levels=("flow",)))
    st_.state_dir.mkdir(parents=True, exist_ok=True)
    prior = {"update": {"devin_checked_at": NOW.isoformat(),
                        "devin_install_failed_at": NOW.isoformat()}}
    (st_.state_dir / "levels.json").write_text(json.dumps(prior), encoding="utf-8")
    levels.run(st_, NOW, seams=seams())
    state = json.loads((st_.state_dir / "levels.json").read_text(encoding="utf-8"))
    assert state["update"] == prior["update"]


def test_run_records_when_each_level_last_ran(tmp_path):
    st_ = s(tmp_path, pulse=config.Pulse(levels=("flow", "full")))
    levels.run(st_, NOW, seams=seams())
    state = json.loads((st_.state_dir / "levels.json").read_text(encoding="utf-8"))
    assert state["last"] == {"flow": NOW.isoformat(), "full": NOW.isoformat()}
    # kept across runs so the collective publisher can read them back
    st2 = s(tmp_path, pulse=config.Pulse(levels=("full",)))
    later = NOW + timedelta(minutes=30)
    levels.run(st2, later, seams=seams())
    state = json.loads((st_.state_dir / "levels.json").read_text(encoding="utf-8"))
    assert state["last"]["flow"] == NOW.isoformat()
    assert state["last"]["full"] == later.isoformat()


def test_nothing_due_runs_nothing_and_writes_no_state(tmp_path):
    st_ = s(tmp_path)
    st_.state_dir.mkdir(parents=True, exist_ok=True)
    future = {"next": {"flow": (NOW + timedelta(hours=1)).isoformat()}}
    (st_.state_dir / "levels.json").write_text(json.dumps(future), encoding="utf-8")
    assert levels.run(st_, NOW, seams=seams()) == {"ran": []}


# --- the pulse never blocks: budgets, stale locks, hung beats (2026-09-25) ----


def test_a_level_past_its_budget_stops_at_the_next_step_boundary(tmp_path, monkeypatch):
    """[pulse] level_budget_s: past the limit the level returns mid-list marked
    with the step it stopped at, run() logs 'level <name> overran ...', and the
    level is rescheduled like any other pass - the rest resumes next pulse."""
    st_ = s(tmp_path, pulse=config.Pulse(levels=("liveness",),
                                         level_budget_s={"liveness": 30},
                                         ports=(("a", 1), ("b", 2), ("c", 3))))
    st_.state_dir.mkdir(parents=True, exist_ok=True)
    clock = {"t": 0.0}
    probed = []
    real_budget = levels._Budget
    monkeypatch.setattr(levels, "_Budget",
                        lambda seconds: real_budget(seconds, clock=lambda: clock["t"]))
    out = levels.run(st_, NOW, seams=seams(
        port_open=lambda port: probed.append(port) or clock.update(t=40.0) or True))
    assert probed == [1]                                 # the later ports never ran
    assert out["liveness"]["overrun"] == "ports"
    assert "level liveness overran 40s at step ports" in \
        st_.log_file.read_text(encoding="utf-8")
    state = json.loads((st_.state_dir / "levels.json").read_text(encoding="utf-8"))
    assert "liveness" in state["next"]                   # rescheduled, not stuck


def test_a_stale_tick_lock_is_taken_over_before_the_levels_run(tmp_path, monkeypatch):
    """A tick.lock whose recorded holder is gone is dropped up front and the
    takeover is logged - the pulse never waits on a dead tick."""
    from agentflow_loop import boot_reconcile
    monkeypatch.setattr(boot_reconcile, "run", lambda *a, **k: {})
    st_ = s(tmp_path, pulse=config.Pulse(levels=("flow",)))
    st_.state_dir.mkdir(parents=True, exist_ok=True)
    st_.lock_file.write_text(json.dumps({"pid": 424242, "started": 1.0}),
                             encoding="utf-8")
    out = levels.run(st_, NOW, seams=seams(pid_alive=lambda pid: False))
    assert out["ran"] == ["flow"]
    assert "tick.lock taken over: holder pid 424242" in \
        st_.log_file.read_text(encoding="utf-8")


def test_the_takeover_log_names_the_holders_last_step(tmp_path, monkeypatch):
    """The 'tick.lock taken over' line carries the heartbeat's last step and
    its age - WHERE the dead tick stopped, not just THAT it did."""
    from agentflow_loop import boot_reconcile
    monkeypatch.setattr(boot_reconcile, "run", lambda *a, **k: {})
    st_ = s(tmp_path, pulse=config.Pulse(levels=("flow",)))
    st_.state_dir.mkdir(parents=True, exist_ok=True)
    st_.lock_file.write_text(json.dumps({"pid": 424242, "started": 1.0}),
                             encoding="utf-8")
    now = time.time()
    tick_watchdog.heartbeat_path(st_.state_dir).write_text(
        json.dumps({"pid": 424242, "step": "queue scan",
                    "step_started": now - 742, "beat_at": now - 700}),
        encoding="utf-8")
    levels.run(st_, NOW, seams=seams(pid_alive=lambda pid: False))
    log = st_.log_file.read_text(encoding="utf-8")
    assert "tick.lock taken over: holder pid 424242" in log
    assert "last step 'queue scan'" in log


def test_the_takeover_log_omits_the_step_without_a_heartbeat(tmp_path, monkeypatch):
    from agentflow_loop import boot_reconcile
    monkeypatch.setattr(boot_reconcile, "run", lambda *a, **k: {})
    st_ = s(tmp_path, pulse=config.Pulse(levels=("flow",)))
    st_.state_dir.mkdir(parents=True, exist_ok=True)
    st_.lock_file.write_text(json.dumps({"pid": 424242, "started": 1.0}),
                             encoding="utf-8")
    levels.run(st_, NOW, seams=seams(pid_alive=lambda pid: False))
    log = st_.log_file.read_text(encoding="utf-8")
    assert "tick.lock taken over: holder pid 424242" in log
    assert "last step" not in log


def test_lock_takeover_runs_boot_reconcile_once(tmp_path, monkeypatch):
    """The takeover is the proof of an unclean end, so it is the reconcile's
    trigger: called once, and a failing reconcile never stops the pulse."""
    from agentflow_loop import boot_reconcile
    calls = []
    monkeypatch.setattr(boot_reconcile, "run",
                        lambda *a, **k: calls.append(a[1]) or {})
    st_ = s(tmp_path, pulse=config.Pulse(levels=("flow",)))
    st_.state_dir.mkdir(parents=True, exist_ok=True)
    st_.lock_file.write_text(json.dumps({"pid": 424242, "started": 1.0}),
                             encoding="utf-8")
    out = levels.run(st_, NOW, seams=seams(pid_alive=lambda pid: False))
    assert calls == ["lock-takeover"] and out["ran"] == ["flow"]

    monkeypatch.setattr(boot_reconcile, "run", lambda *a, **k: 1 / 0)
    st_.lock_file.write_text(json.dumps({"pid": 424242, "started": 1.0}),
                             encoding="utf-8")
    out = levels.run(st_, NOW + timedelta(hours=1),
                     seams=seams(pid_alive=lambda pid: False))
    assert out["ran"] == ["flow"]
    assert "boot reconcile failed" in st_.log_file.read_text(encoding="utf-8")


def test_a_live_fresh_lock_is_never_taken_over(tmp_path):
    st_ = s(tmp_path, pulse=config.Pulse(levels=("flow",)))
    st_.state_dir.mkdir(parents=True, exist_ok=True)
    st_.lock_file.write_text(json.dumps({"pid": 424242, "started": 1.0}),
                             encoding="utf-8")
    levels.run(st_, NOW, seams=seams(pid_alive=lambda pid: True))
    log = st_.log_file.read_text(encoding="utf-8") if st_.log_file.exists() else ""
    assert "taken over" not in log


def test_a_live_beating_old_lock_is_never_taken_over(tmp_path):
    """The heartbeat veto: a lock past the stale age whose holder pid is alive
    and still beating inside its own watchdog budget is a progressing tick -
    levels.run's up-front takeover must leave it alone."""
    st_ = s(tmp_path, pulse=config.Pulse(levels=("flow",)))
    st_.state_dir.mkdir(parents=True, exist_ok=True)
    st_.lock_file.write_text(json.dumps({"pid": 424242, "started": 1.0}),
                             encoding="utf-8")
    old = time.time() - 1200
    os.utime(st_.lock_file, (old, old))                # past the age rule
    tick_watchdog.heartbeat_path(st_.state_dir).write_text(
        json.dumps({"pid": 424242, "step": "headless X",
                    "step_started": old, "beat_at": time.time() - 30}),
        encoding="utf-8")
    levels.run(st_, NOW, seams=seams(pid_alive=lambda pid: True))
    log = st_.log_file.read_text(encoding="utf-8") if st_.log_file.exists() else ""
    assert "taken over" not in log
    assert st_.lock_file.exists()


class _FakeTimer:
    """threading.Timer's seam for the watchdog wiring tests: records
    (interval, fn) and never fires - the tests only check it was cancelled."""
    def __init__(self, interval, fn, made):
        self.interval, self.fn = interval, fn
        self.daemon = False
        self.cancelled = False
        made.append(self)

    def start(self):
        pass

    def cancel(self):
        self.cancelled = True


def test_flow_starts_and_stops_the_tick_watchdog(tmp_path, monkeypatch):
    """The flow level guards its locked queue section with the same watchdog the
    tick uses: the timer is cancelled and the active watchdog cleared whether
    the pass returns or raises."""
    st_ = s(tmp_path)
    accounts_ok(st_)
    timers = []
    real = tick_watchdog.Watchdog

    def make(settings_, **kw):
        return real(settings_,
                    timer_factory=lambda i, f: _FakeTimer(i, f, timers),
                    log=lambda line: None, **kw)

    monkeypatch.setattr(tick_watchdog, "Watchdog", make)
    monkeypatch.setattr(tick, "queue_maintenance",
                        lambda *a, **k: {"blocked": [], "dispatched": [], "errors": []})
    try:
        levels.flow(st_, {}, NOW, seams())
        assert timers and timers[0].cancelled and tick_watchdog._active is None
        assert not st_.lock_file.exists()

        def boom(settings_):
            raise RuntimeError("deps exploded")

        with pytest.raises(RuntimeError, match="exploded"):
            levels.flow(st_, {}, NOW, seams(deps=boom))
        assert timers[1].cancelled and tick_watchdog._active is None
        assert not st_.lock_file.exists()
    finally:
        tick_watchdog._active = None


def test_liveness_reaps_a_hung_tick_older_than_the_cap(tmp_path):
    """[pulse] max_tick_age_s: this install's own tick/pulse processes past the
    age cap are ended through the kill seam, with pid and age logged - a hung
    beat can no longer hold tick.lock against every level."""
    st_ = s(tmp_path, pulse=config.Pulse(max_tick_age_s=1800))
    st_.state_dir.mkdir(parents=True, exist_ok=True)
    ended = []
    old = NOW.timestamp() - 1900
    sm = seams(loop_procs=lambda: [
                   {"pid": 4242, "verb": "tick", "started": old},          # hung: reaped
                   {"pid": 4343, "verb": "pulse", "started": NOW.timestamp() - 10},
                   {"pid": os.getpid(), "verb": "tick", "started": old}],  # self: never
               terminate_proc=lambda pid: ended.append(pid) or True)
    out = levels.liveness(st_, {}, NOW, sm)
    assert ended == [4242] and out["terminated"] == [4242]
    assert "ended hung agentflow tick pid 4242" in \
        st_.log_file.read_text(encoding="utf-8")


def test_the_hung_sweep_names_the_ended_ticks_last_step(tmp_path):
    """max_tick_age_s reaps by pid and age; the heartbeat the ended process
    left names the step it hung in - the pid check keeps a leftover beat from
    being misattributed to it."""
    st_ = s(tmp_path, pulse=config.Pulse(max_tick_age_s=1800))
    st_.state_dir.mkdir(parents=True, exist_ok=True)
    ended = []
    now = NOW.timestamp()                    # beat stale past the cap, after the start
    tick_watchdog.heartbeat_path(st_.state_dir).write_text(
        json.dumps({"pid": 4242, "step": "drain_inbox",
                    "step_started": now - 1900, "beat_at": now - 1850}),
        encoding="utf-8")
    sm = seams(loop_procs=lambda: [
                   {"pid": 4242, "verb": "tick", "started": NOW.timestamp() - 1900}],
               terminate_proc=lambda pid: ended.append(pid) or True)
    out = levels.liveness(st_, {}, NOW, sm)
    assert ended == [4242] and out["terminated"] == [4242]
    log = st_.log_file.read_text(encoding="utf-8")
    assert "ended hung agentflow tick pid 4242" in log
    assert "last step 'drain_inbox'" in log


def test_the_hung_sweep_ignores_a_beat_left_by_another_pid(tmp_path):
    st_ = s(tmp_path, pulse=config.Pulse(max_tick_age_s=1800))
    st_.state_dir.mkdir(parents=True, exist_ok=True)
    ended = []
    now = time.time()
    tick_watchdog.heartbeat_path(st_.state_dir).write_text(
        json.dumps({"pid": 9999, "step": "drain_inbox",
                    "step_started": now - 1200, "beat_at": now - 700}),
        encoding="utf-8")
    sm = seams(loop_procs=lambda: [
                   {"pid": 4242, "verb": "tick", "started": NOW.timestamp() - 1900}],
               terminate_proc=lambda pid: ended.append(pid) or True)
    out = levels.liveness(st_, {}, NOW, sm)
    assert ended == [4242] and out["terminated"] == [4242]
    log = st_.log_file.read_text(encoding="utf-8")
    assert "ended hung agentflow tick pid 4242" in log
    assert "last step" not in log


def test_the_hung_sweep_leaves_processes_without_a_provable_age_alone(tmp_path):
    st_ = s(tmp_path, pulse=config.Pulse(max_tick_age_s=1800))
    ended = []
    sm = seams(loop_procs=lambda: [{"pid": 4242, "verb": "tick", "started": None}],
               terminate_proc=lambda pid: ended.append(pid) or True)
    assert levels.liveness(st_, {}, NOW, sm).get("terminated") is None and ended == []


def test_the_hung_sweep_is_off_when_max_tick_age_s_is_zero(tmp_path):
    st_ = s(tmp_path, pulse=config.Pulse(max_tick_age_s=0))
    ended = []
    sm = seams(loop_procs=lambda: [{"pid": 4242, "verb": "tick", "started": 1.0}],
               terminate_proc=lambda pid: ended.append(pid) or True)
    assert levels.liveness(st_, {}, NOW, sm).get("terminated") is None and ended == []


def test_the_sweep_lists_only_agentflows_own_tick_and_pulse(tmp_path, monkeypatch):
    """loop_procs is the reaper's whole world: precheck workers, the queue
    server, foreign pythons and non-AgentFlow processes are never candidates."""
    from agentflow_loop import doctor
    monkeypatch.setattr(doctor, "running_python_processes", lambda: [
        (r"C:\x\.venv\Scripts\pythonw.exe", "pythonw -m agentflow_loop.cli tick", 11, 1),
        (r"C:\x\.venv\Scripts\pythonw.exe", "pythonw -m agentflow_loop.cli pulse", 12, 1),
        (r"C:\x\.venv\Scripts\pythonw.exe",
         "pythonw -m agentflow_loop.cli precheck-run R:D.md", 13, 1),
        (r"C:\x\.venv\Scripts\python.exe", "python -m directive_queue_mcp.server", 14, 1),
        (r"C:\x\devin.exe", "devin -d C:/work", 15, 1),
    ])
    monkeypatch.setattr(levels, "_proc_started", lambda pid: 100.0)
    out = levels._loop_procs()
    assert [p["pid"] for p in out] == [11, 12]
    assert [p["verb"] for p in out] == ["tick", "pulse"]


def test_the_resident_pulse_serve_supervisor_is_never_a_reap_candidate(monkeypatch):
    """`pulse --serve` (and its venv shim) is the core supervisor: long-lived and silent
    between passes. Listing it made the quiet-beat reaper end it after 1800 s; the
    watchdog's shell-heartbeat check owns its liveness instead."""
    from agentflow_loop import doctor
    monkeypatch.setattr(doctor, "running_python_processes", lambda: [
        ("C:/x/.venv/Scripts/pythonw.exe", "pythonw -m agentflow_loop.cli pulse --serve", 21, 1),
        ("C:/x/.venv/Scripts/python.exe", "python -m agentflow_loop.cli pulse --serve", 22, 21),
        ("C:/x/.venv/Scripts/pythonw.exe", "pythonw -m agentflow_loop.cli pulse", 23, 1),
        ("C:/x/.venv/Scripts/pythonw.exe", "pythonw -m agentflow_loop.cli tick", 24, 1),
    ])
    monkeypatch.setattr(levels, "_proc_started", lambda pid: 100.0)
    assert [p["pid"] for p in levels._loop_procs()] == [23, 24]


def test_liveness_sweeps_hung_beats_before_the_update_block(tmp_path):
    """The reaper runs FIRST: update.run and mailbox_recycle used to sit ahead
    of it (behind no note_step either), so a 120s hard stop inside them starved
    the sweep and hung beats lived 2000-3165s past the 1800s bound."""
    calls = []

    def git(repo, *args):
        calls.append("git")
        if args == ("rev-parse", "--abbrev-ref", "HEAD"):
            return 0, "main"
        if args == ("rev-parse", "HEAD"):
            return 0, "aaa"
        if args == ("rev-parse", "origin/main"):
            return 0, "bbb"
        if args[:2] == ("rev-parse", "--git-path"):
            return 0, ".git/x"
        if args[:2] == ("rev-list", "--count"):
            return 0, "0"
        if args[:1] == ("for-each-ref",):
            return 0, ""
        if args == ("merge", "--ff-only", "origin/main"):
            return 0, ""
        raise AssertionError(args)

    st_ = s(tmp_path, pulse=config.Pulse(auto_update=True, max_tick_age_s=1800))
    sm = seams(git=git, exists=lambda p: False,
               loop_procs=lambda: calls.append("sweep") or [],
               terminate_proc=lambda pid: True)
    out = levels.liveness(st_, {}, NOW, sm)
    assert calls and calls[0] == "sweep"
    assert out["update"] == {"updated": False}


def test_a_beating_old_tick_is_not_reaped_for_wall_age(tmp_path):
    """A tick whose step heartbeat is still fresh is alive and stepping - wall
    age alone never reaps it: the age is measured from tick.heartbeat.json's
    beat_at when the file names this pid."""
    st_ = s(tmp_path, pulse=config.Pulse(max_tick_age_s=1800))
    st_.state_dir.mkdir(parents=True, exist_ok=True)
    old = NOW.timestamp() - 1900
    tick_watchdog.heartbeat_path(st_.state_dir).write_text(
        json.dumps({"pid": 4242, "step": "queue row X.md",
                    "step_started": old, "beat_at": NOW.timestamp() - 30}),
        encoding="utf-8")
    ended = []
    sm = seams(loop_procs=lambda: [{"pid": 4242, "verb": "tick", "started": old}],
               terminate_proc=lambda pid: ended.append(pid) or True)
    out = levels.liveness(st_, {}, NOW, sm)
    assert ended == [] and out.get("terminated") is None


def test_a_tick_quiet_past_the_cap_is_reaped_on_heartbeat_age(tmp_path):
    """beat_at, not the process start, is the age when the heartbeat names the
    pid: a tick silent past the cap is the hang the reaper is for."""
    st_ = s(tmp_path, pulse=config.Pulse(max_tick_age_s=1800))
    st_.state_dir.mkdir(parents=True, exist_ok=True)
    tick_watchdog.heartbeat_path(st_.state_dir).write_text(
        json.dumps({"pid": 4242, "step": "queue row X.md",
                    "step_started": NOW.timestamp() - 3000,
                    "beat_at": NOW.timestamp() - 1900}),
        encoding="utf-8")
    ended = []
    sm = seams(loop_procs=lambda: [
                   {"pid": 4242, "verb": "tick",
                    "started": NOW.timestamp() - 3000}],
               terminate_proc=lambda pid: ended.append(pid) or True)
    levels.liveness(st_, {}, NOW, sm)
    assert ended == [4242]


def test_a_heartbeat_naming_another_pid_is_no_alibi(tmp_path):
    """A beat recorded by a different pid proves nothing about this one - the
    process falls back to its recorded start (wall age)."""
    st_ = s(tmp_path, pulse=config.Pulse(max_tick_age_s=1800))
    st_.state_dir.mkdir(parents=True, exist_ok=True)
    tick_watchdog.heartbeat_path(st_.state_dir).write_text(
        json.dumps({"pid": 9999, "step": "queue row X.md",
                    "step_started": 1.0, "beat_at": NOW.timestamp()}),
        encoding="utf-8")
    ended = []
    sm = seams(loop_procs=lambda: [
                   {"pid": 4242, "verb": "tick",
                    "started": NOW.timestamp() - 1900}],
               terminate_proc=lambda pid: ended.append(pid) or True)
    levels.liveness(st_, {}, NOW, sm)
    assert ended == [4242]


def test_a_pulse_beat_uses_pulse_phases_as_its_step_record(tmp_path):
    """A `pulse` beat leaves no tick heartbeat of its own; the newest stamp in
    pulse-phases.json is its step record - fresh means stepping, stale past
    the cap means hung."""
    st_ = s(tmp_path, pulse=config.Pulse(max_tick_age_s=1800))
    st_.state_dir.mkdir(parents=True, exist_ok=True)
    phases = st_.state_dir / "pulse-phases.json"
    phases.write_text(json.dumps({"dead_dispatches": NOW.timestamp() - 30}),
                      encoding="utf-8")
    ended = []
    sm = seams(loop_procs=lambda: [
                   {"pid": 4242, "verb": "pulse",
                    "started": NOW.timestamp() - 1900}],
               terminate_proc=lambda pid: ended.append(pid) or True)
    assert levels.liveness(st_, {}, NOW, sm).get("terminated") is None
    assert ended == []
    phases.write_text(json.dumps({"dead_dispatches": NOW.timestamp() - 1900}),
                      encoding="utf-8")
    levels.liveness(st_, {}, NOW, sm)
    assert ended == [4242]


def test_stale_pulse_stamps_are_not_this_beats_progress(tmp_path):
    """pulse-phases.json is shared, not per-pid: a stamp older than the process's
    start is a leftover, and with no readable start no stamp counts at all."""
    st_ = s(tmp_path, pulse=config.Pulse(max_tick_age_s=1800))
    st_.state_dir.mkdir(parents=True, exist_ok=True)
    (st_.state_dir / "pulse-phases.json").write_text(
        json.dumps({"dead_dispatches": NOW.timestamp() - 3000}), encoding="utf-8")
    began = NOW.timestamp() - 100
    assert levels._step_marks(st_, {"pid": 7, "verb": "pulse", "started": began}) == []
    assert levels._step_marks(st_, {"pid": 7, "verb": "pulse", "started": None}) == []
    (st_.state_dir / "pulse-phases.json").write_text(
        json.dumps({"dead_dispatches": NOW.timestamp() - 30}), encoding="utf-8")
    assert levels._step_marks(st_, {"pid": 7, "verb": "pulse", "started": began}) \
        == [NOW.timestamp() - 30]
    ended = []
    sm = seams(loop_procs=lambda: [{"pid": 4242, "verb": "pulse", "started": None}],
               terminate_proc=lambda pid: ended.append(pid) or True)
    levels.liveness(st_, {}, NOW, sm)
    assert ended == []                       # unknown start: left alone, never guessed at


def test_liveness_notes_the_update_steps_for_a_hard_stop(tmp_path, monkeypatch):
    """The note_step breadcrumbs: under run_level's journal a hard stop inside
    update.run or mailbox_recycle names the step it died in."""
    st_ = s(tmp_path, pulse=config.Pulse(auto_update=True))
    monkeypatch.setattr(levels.update, "run", lambda *a: {"u": 1})
    monkeypatch.setattr(levels.mailbox_recycle, "run", lambda *a: {"r": 1})
    monkeypatch.setattr(levels.update, "devin_cli", lambda *a: {"d": 1})
    marks = []
    tick_watchdog._journal.current = SimpleNamespace(note=marks.append)
    try:
        out = levels.liveness(st_, {}, NOW, seams())
    finally:
        tick_watchdog._journal.current = None
    assert out["update"] == {"u": 1} and out["mailbox_recycle"] == {"r": 1}
    assert marks.index("update") < marks.index("mailbox_recycle")


def test_flow_records_the_held_list_for_the_beat_report(tmp_path, monkeypatch):
    """Approved-but-held directives retry every flow pass; the last pass's
    holds land in levels.json so `agentflow beat-report` can name them."""
    st_ = s(tmp_path)
    accounts_ok(st_)
    monkeypatch.setattr(tick, "queue_maintenance",
                        lambda *a, **k: {"blocked": [], "dispatched": [], "errors": [],
                                         "held": ["R/Held.md"],
                                         "held_reasons": {"R/Held.md": ["Dep.md is Queued"]}})
    state = {}
    out = levels.flow(st_, state, NOW, seams())
    assert out["held"] == ["R/Held.md"]
    assert state["held"] == [{"key": "R/Held.md", "reasons": ["Dep.md is Queued"]}]


# --- liveness -------------------------------------------------------------------


def test_a_ready_task_is_started_once_not_again_within_ten_minutes(tmp_path):
    st_ = s(tmp_path, pulse=config.Pulse(tasks=("AgentFlow Chat",)))
    calls = []
    sm = seams(task_state=lambda name: "Ready", start_task=lambda name: calls.append(name) or True)
    state = {}
    out = levels.liveness(st_, state, NOW, sm)
    assert out["started"] == ["AgentFlow Chat"] and calls == ["AgentFlow Chat"]
    levels.liveness(st_, state, NOW + timedelta(minutes=5), sm)
    assert calls == ["AgentFlow Chat"]                            # may still be starting
    levels.liveness(st_, state, NOW + timedelta(minutes=11), sm)
    assert calls == ["AgentFlow Chat"] * 2


def test_a_disabled_task_is_left_alone(tmp_path):
    st_ = s(tmp_path, pulse=config.Pulse(tasks=("AgentFlow Chat",)))
    calls = []
    sm = seams(task_state=lambda name: "Disabled", start_task=lambda name: calls.append(name) or True)
    assert levels.liveness(st_, {}, NOW, sm)["started"] == [] and calls == []


def test_a_port_going_down_and_back_notifies_once_each(tmp_path):
    notes = Notes()
    st_ = s(tmp_path, pulse=config.Pulse(ports=(("gateway", 18789),)))
    up = {"v": True}
    sm = seams(port_open=lambda port: up["v"], notifier=lambda settings: notes)
    state = {}
    out = levels.liveness(st_, state, NOW, sm)                    # first sighting: silent
    assert notes.lines == [] and out == {"started": [], "down": [], "back": []}
    up["v"] = False
    out = levels.liveness(st_, state, NOW + timedelta(minutes=2), sm)
    assert "gateway is down" in notes.lines[0] and "127.0.0.1:18789" in notes.lines[0]
    assert out["down"] == ["gateway"]
    levels.liveness(st_, state, NOW + timedelta(minutes=4), sm)
    assert len(notes.lines) == 1                                  # still down: silent
    up["v"] = True
    out = levels.liveness(st_, state, NOW + timedelta(minutes=6), sm)
    assert "gateway is back" in notes.lines[-1] and out["back"] == ["gateway"]


def test_liveness_never_updates_when_auto_update_is_off(tmp_path):
    calls = []
    st_ = s(tmp_path, pulse=config.Pulse(tasks=("AgentFlow Chat",)))
    sm = seams(git=lambda repo, *a: calls.append(a) or (0, "main"))
    out = levels.liveness(st_, {}, NOW, sm)
    assert "update" not in out and calls == []


def test_liveness_runs_update_first_when_auto_update_is_on(tmp_path):
    calls = []

    def git(repo, *args):
        calls.append(("git", args))
        if args == ("rev-parse", "--abbrev-ref", "HEAD"):
            return 0, "main"
        if args == ("rev-parse", "HEAD"):
            return 0, "aaa"
        if args == ("rev-parse", "origin/main"):
            return 0, "bbb"
        if args[:2] == ("rev-parse", "--git-path"):
            return 0, ".git/x"
        if args[:2] == ("rev-list", "--count"):
            return 0, "0"
        if args[:1] == ("for-each-ref",):
            return 0, ""
        if args == ("merge", "--ff-only", "origin/main"):
            return 0, ""
        raise AssertionError(args)

    def devin(exe, *args):
        calls.append(("devin", args))
        return 0, "You are already on the latest version."

    st_ = s(tmp_path, pulse=config.Pulse(tasks=("AgentFlow Chat",), auto_update=True))
    sm = seams(git=git, exists=lambda p: False, devin=devin,
               task_state=lambda name: calls.append(("state", name)) or "Running")
    out = levels.liveness(st_, {}, NOW, sm)
    assert out["update"] == {"updated": False}
    assert out["devin_cli"] == {"skipped": "current"}
    kinds = [c[0] for c in calls]
    # repo update first, the devin_cli check next, the task checks last
    assert kinds == ["git"] * kinds.count("git") + ["devin", "state"]


def test_liveness_calls_the_low_ram_watch_and_records_the_readings(tmp_path):
    st_ = s(tmp_path)
    st_.state_dir.mkdir(parents=True, exist_ok=True)
    calls = []
    result = SimpleNamespace(before=1.2, after=2.8)
    sm = seams(low_ram_watch=lambda settings: calls.append(settings) or result)
    out = levels.liveness(st_, {}, NOW, sm)
    assert calls == [st_]
    assert out["low_ram_watch"] == {"before": 1.2, "after": 2.8}
    log = st_.log_file.read_text(encoding="utf-8")
    assert "low_ram_watch" in log and "1.2" in log and "2.8" in log


def test_liveness_survives_the_low_ram_watch_raising(tmp_path):
    st_ = s(tmp_path, pulse=config.Pulse(tasks=("AgentFlow Chat",)))
    st_.state_dir.mkdir(parents=True, exist_ok=True)

    def boom(settings):
        raise RuntimeError("watch exploded")

    sm = seams(low_ram_watch=boom, task_state=lambda name: "Ready",
               start_task=lambda name: True)
    out = levels.liveness(st_, {}, NOW, sm)
    assert "low_ram_watch" not in out
    assert out["started"] == ["AgentFlow Chat"]
    assert "low_ram_watch failed: watch exploded" in \
        st_.log_file.read_text(encoding="utf-8")


def test_liveness_works_when_the_low_ram_watch_seam_is_absent(tmp_path):
    st_ = s(tmp_path)
    out = levels.liveness(st_, {}, NOW, seams())
    assert "low_ram_watch" not in out


def test_default_seams_low_ram_watch_delegates_lazily(monkeypatch):
    from agentflow_loop import reclaim_auto
    calls = []
    monkeypatch.setattr(reclaim_auto, "watch",
                        lambda settings: calls.append(settings) or "answer")
    assert levels.default_seams().low_ram_watch("settings") == "answer"
    assert calls == ["settings"]


# --- flow -----------------------------------------------------------------------


def test_flow_watches_first_even_when_the_rest_is_skipped(tmp_path):
    st_ = s(tmp_path)                                             # no accounts-ok file
    seen = {}
    sm = seams(watch=lambda s_, n: seen.update(watched=True) or {"w": 1},
               deps=lambda s_: seen.update(deps=True))
    out = levels.flow(st_, {}, NOW, sm)
    assert "skipped" in out and seen["watched"] and out["watch"] == {"w": 1}
    assert "deps" not in seen                                     # the queue was never touched


def test_flow_skips_on_a_stale_accounts_ok(tmp_path):
    st_ = s(tmp_path)                                             # full_minutes (30, 30) -> 65 min freshness
    accounts_ok(st_, NOW - timedelta(minutes=70))
    assert "skipped" in levels.flow(st_, {}, NOW, seams())


def test_flow_skips_on_low_ram(tmp_path):
    st_ = s(tmp_path)
    accounts_ok(st_)
    out = levels.flow(st_, {}, NOW, seams(enough_ram=lambda s_: (False, "only 1.0 GB free RAM")))
    assert "1.0 GB" in out["skipped"]


def test_flow_skips_while_a_tick_holds_the_lock(tmp_path):
    st_ = s(tmp_path)
    st_.state_dir.mkdir(parents=True, exist_ok=True)
    accounts_ok(st_)
    assert st.acquire_lock(st_.lock_file)                         # the tick's own lock
    try:
        out = levels.flow(st_, {}, NOW, seams())
        assert out["skipped"] == "another tick is running"
    finally:
        st.release_lock(st_.lock_file)


def test_flow_passes_dispatch_ok_false_when_devin_is_paused(tmp_path, monkeypatch):
    st_ = s(tmp_path)
    accounts_ok(st_)
    seen = {}
    monkeypatch.setattr(tick, "budget_gates", lambda s_, now, fn: (True, False))
    monkeypatch.setattr(tick, "queue_maintenance",
                        lambda *a, **k: seen.update(kw=k) or {"blocked": [], "dispatched": [], "errors": []})
    levels.flow(st_, {}, NOW, seams())
    assert seen["kw"]["dispatch_ok"] is False


def test_flow_runs_queue_maintenance_and_the_snapshot(tmp_path, monkeypatch):
    st_ = s(tmp_path)
    accounts_ok(st_)
    seen = {}
    monkeypatch.setattr(board, "enabled", lambda s_: True)
    monkeypatch.setattr(board, "focus_repos", lambda s_: {"R"})
    monkeypatch.setattr(tick, "queue_maintenance",
                        lambda *a, **k: seen.update(maint=a) or
                        {"blocked": [], "dispatched": ["R/X.md"], "errors": []})
    sm = seams(snapshot=lambda s_, now: seen.update(snap=True))
    out = levels.flow(st_, {}, NOW, sm)
    assert seen["maint"] and seen["snap"]
    assert out["dispatched"] == ["R/X.md"] and out["snapshot"] is True and "watch" in out


def test_flow_calls_the_specialist_lane_only_when_enabled(tmp_path, monkeypatch):
    from agentflow_loop import specialists
    calls = []
    monkeypatch.setattr(specialists, "run",
                        lambda settings, now: calls.append(now) or {"summarized": []})
    st_ = s(tmp_path, specialists={"enabled": False})
    out = levels.flow(st_, {}, NOW, seams())
    assert calls == [] and "specialists" not in out
    st_ = s(tmp_path, specialists={"enabled": True})
    out = levels.flow(st_, {}, NOW, seams())
    assert calls == [NOW] and out["specialists"] == {"summarized": []}


def test_flow_publishes_collective_status_last_when_enabled(tmp_path, monkeypatch):
    from agentflow_loop import collective
    calls = []
    monkeypatch.setattr(collective, "publish_if_changed",
                        lambda st_, now, sm: calls.append(now) or {"published": True})
    st_ = s(tmp_path, collective={"enabled": True, "label": "Laptop"})
    out = levels.flow(st_, {}, NOW, seams())     # no accounts-ok: skips early, still publishes
    assert "skipped" in out and out["collective"] == {"published": True} and calls == [NOW]


def test_flow_leaves_collective_alone_when_disabled(tmp_path, monkeypatch):
    from agentflow_loop import collective
    monkeypatch.setattr(collective, "publish_if_changed",
                        lambda *a: pytest.fail("publish_if_changed called"))
    out = levels.flow(s(tmp_path), {}, NOW, seams())
    assert "collective" not in out


def test_a_collective_failure_is_a_result_not_a_crash(tmp_path, monkeypatch):
    from agentflow_loop import collective

    def boom(st_, now, sm):
        raise RuntimeError("publish exploded")

    monkeypatch.setattr(collective, "publish_if_changed", boom)
    st_ = s(tmp_path, collective={"enabled": True})
    out = levels.flow(st_, {}, NOW, seams())
    assert out["collective"] == {"error": "publish exploded"} and "watch" in out


# --- flow: power full/max dispatch self-heal (pipeline-v2 D2, 3.E) ------------


def _git_recorder(calls, *, branch="main", dirty="", merge=(0, "")):
    """A seams.git that logs argv and answers the self-heal's three reads:
    abbrev-ref -> `branch`, status --porcelain -> `dirty`, merge -> `merge`."""
    def git(repo, *args, **kw):
        calls.append(args)
        if args[:1] == ("merge",):
            return merge
        if args[:2] == ("rev-parse", "--abbrev-ref"):
            return (0, branch)
        if args[:1] == ("status",):
            return (0, dirty)
        return (0, "")
    return git


def test_flow_fast_forwards_a_behind_main_at_power_full_then_dispatches(tmp_path, monkeypatch):
    st_ = s(tmp_path)
    accounts_ok(st_)
    power.set_mode(st_, "full", now=NOW)
    git_calls, maint = [], {}
    monkeypatch.setattr(tick, "budget_gates", lambda s_, now, fn: (True, True))
    monkeypatch.setattr(tick, "queue_maintenance",
                        lambda *a, **k: maint.update(ran=True) or
                        {"blocked": [], "dispatched": [], "errors": []})
    sm = seams(watch=lambda s_, n: {"behind": {"AgentFlow": 2}},
               git=_git_recorder(git_calls))
    out = levels.flow(st_, {}, NOW, sm)
    assert "skipped" not in out
    assert maint["ran"]
    # the two reads precede it; the ONLY git write is the ff-only merge
    writes = [c for c in git_calls
              if c[:1] not in {("rev-parse",), ("status",), ("ls-files",), ("diff",)}]
    assert writes == [("merge", "--ff-only", "origin/main")]


def test_ff_self_heal_targets_the_canonical_remote_never_origin(tmp_path):
    calls = []
    sm = seams(git=_git_recorder(calls), canonical_remote=lambda repo: "upstream")
    assert levels._ff_only_self_heal(s(tmp_path), sm, 2, "full") is None
    assert ("merge", "--ff-only", "upstream/main") in calls
    assert not any("origin/main" in " ".join(c) for c in calls)


def test_ff_self_heal_refuses_without_a_canonical_remote(tmp_path):
    calls = []
    sm = seams(git=_git_recorder(calls), canonical_remote=lambda repo: None)
    assert levels._ff_only_self_heal(s(tmp_path), sm, 2, "full") == \
        "no canonical remote resolved"
    assert not any(c[:1] == ("merge",) for c in calls)


def test_flow_still_skips_a_behind_main_at_power_normal(tmp_path):
    st_ = s(tmp_path)
    accounts_ok(st_)
    git_calls = []
    sm = seams(watch=lambda s_, n: {"behind": {"AgentFlow": 2}},
               git=_git_recorder(git_calls))
    out = levels.flow(st_, {}, NOW, sm)
    assert out["skipped"] == \
        "checkout is 2 commit(s) behind origin - queue work waits for auto-update"
    assert git_calls == []                        # no self-heal attempt at normal


def test_flow_keeps_skipping_when_ff_only_refuses_or_the_tree_is_dirty(tmp_path, monkeypatch):
    monkeypatch.setattr(tick, "queue_maintenance",
                        lambda *a, **k: pytest.fail("queue_maintenance must not run"))

    st_ = s(tmp_path)
    accounts_ok(st_)
    power.set_mode(st_, "full", now=NOW)
    refused = (128, "fatal: Not possible to fast-forward")
    sm = seams(watch=lambda s_, n: {"behind": {"AgentFlow": 2}},
               git=_git_recorder([], merge=refused))
    out = levels.flow(st_, {}, NOW, sm)
    assert out["skipped"].endswith(
        "(ff-only refused: fatal: Not possible to fast-forward)")

    st_ = s(tmp_path / "dirty")
    accounts_ok(st_)
    power.set_mode(st_, "full", now=NOW)
    sm = seams(watch=lambda s_, n: {"behind": {"AgentFlow": 2}},
               git=_git_recorder([], dirty=" M tracked.py\n"))
    out = levels.flow(st_, {}, NOW, sm)
    assert out["skipped"].endswith("(ff-only refused: checkout is dirty)")


def test_flow_refreshes_a_stale_accounts_ok_at_power_full(tmp_path, monkeypatch):
    from agentflow_loop import accounts
    st_ = s(tmp_path)
    accounts_ok(st_, NOW - timedelta(minutes=70))   # past the 65-min freshness
    power.set_mode(st_, "full", now=NOW)
    seen = {}
    monkeypatch.setattr(accounts, "check_all",
                        lambda s_: seen.update(ran=True) or
                        [accounts.AccountCheck(True, "claude", "ok"),
                         accounts.AccountCheck(True, "devin", "ok")])
    monkeypatch.setattr(tick, "budget_gates", lambda s_, now, fn: (True, True))
    monkeypatch.setattr(tick, "queue_maintenance",
                        lambda *a, **k: seen.update(maint=True) or
                        {"blocked": [], "dispatched": [], "errors": []})
    out = levels.flow(st_, {}, NOW, seams())
    assert seen["ran"] and seen["maint"] and "skipped" not in out
    stamp = (st_.state_dir / "accounts-ok").read_text(encoding="utf-8").strip()
    assert stamp == NOW.isoformat(timespec="seconds")   # written exactly as the tick writes it


def test_flow_keeps_the_skip_when_a_full_mode_account_check_fails(tmp_path, monkeypatch):
    from agentflow_loop import accounts
    st_ = s(tmp_path)
    power.set_mode(st_, "full", now=NOW)            # no accounts-ok file at all
    monkeypatch.setattr(accounts, "check_all",
                        lambda s_: [accounts.AccountCheck(True, "claude", "ok"),
                                    accounts.AccountCheck(False, "devin", "auth expired")])
    out = levels.flow(st_, {}, NOW, seams())
    assert out["skipped"] == "no recent account check (account check failed: devin)"
    assert not (st_.state_dir / "accounts-ok").exists()


def test_flow_records_dispatch_skipped_with_a_streak(tmp_path, monkeypatch):
    st_ = s(tmp_path)
    accounts_ok(st_)
    state = {}
    behind = seams(watch=lambda s_, n: {"behind": {"AgentFlow": 2}})
    levels.flow(st_, state, NOW, behind)
    assert state["dispatch_skipped"]["streak"] == 1
    levels.flow(st_, state, NOW + timedelta(minutes=4), behind)
    rec = state["dispatch_skipped"]
    assert rec["streak"] == 2 and rec["mode"] == "normal"
    assert rec["reason"].startswith("checkout is 2 commit(s) behind origin")
    # a caught-up pass reaches the queue step with dispatch_ok and clears it
    monkeypatch.setattr(tick, "budget_gates", lambda s_, now, fn: (True, True))
    monkeypatch.setattr(tick, "queue_maintenance",
                        lambda *a, **k: {"blocked": [], "dispatched": [], "errors": []})
    levels.flow(st_, state, NOW + timedelta(minutes=8), seams())
    assert "dispatch_skipped" not in state


def test_flow_records_the_devin_budget_gate_as_a_skip(tmp_path, monkeypatch):
    st_ = s(tmp_path)
    accounts_ok(st_)
    state = {}
    monkeypatch.setattr(tick, "budget_gates", lambda s_, now, fn: (True, False))
    monkeypatch.setattr(tick, "queue_maintenance",
                        lambda *a, **k: {"blocked": [], "dispatched": [], "errors": []})
    out = levels.flow(st_, state, NOW, seams())
    assert out["skipped"] == "devin budget gate: dispatch_ok=false"
    assert state["dispatch_skipped"]["reason"] == "devin budget gate: dispatch_ok=false"


# --- attention -------------------------------------------------------------------


def test_attention_respects_quiet_hours(tmp_path):
    st_ = s(tmp_path)
    out = levels.attention(st_, {}, NOW.replace(hour=23), seams())
    assert "skipped" in out


def test_attention_records_attention_sent_only_when_a_message_leaves(tmp_path, monkeypatch):
    st_ = s(tmp_path)
    sent = {"v": True}
    monkeypatch.setitem(vars(tick), "decisions_pass", lambda *a: {"sent": sent["v"]})
    state = {}
    levels.attention(st_, state, NOW, seams())
    assert state["attention_sent"] == NOW.isoformat()
    out = levels.attention(st_, state, NOW + timedelta(minutes=30), seams())
    assert "skipped" in out                                       # inside the hourly gap
    sent["v"] = False
    state2 = {}
    levels.attention(st_, state2, NOW, seams())
    assert not state2.get("attention_sent")                       # nothing sent, nothing recorded


def test_attention_runs_again_after_the_gap(tmp_path, monkeypatch):
    st_ = s(tmp_path)
    calls = []
    monkeypatch.setitem(vars(tick), "decisions_pass", lambda *a: calls.append(1) or {"sent": False})
    state = {"attention_sent": (NOW - timedelta(minutes=61)).isoformat()}
    levels.attention(st_, state, NOW, seams())
    assert calls == [1]


# --- full ------------------------------------------------------------------------


def test_full_only_spawns_a_tick(tmp_path):
    calls = []
    out = levels.full(s(tmp_path), {}, NOW, seams(spawn_tick=lambda: calls.append(1)))
    assert out == {"spawned": True} and calls == [1]


def test_with_auto_update_behind_upstream_is_not_announced():
    from agentflow_loop import levels
    sent = []
    inner = type("N", (), {"notify": lambda self, t, urgent=False: sent.append(t) or "sent"})()
    q = levels._QuietBehind(inner)
    assert q.notify("AgentFlow: main is 3 behind origin/main") == "sent" and sent == []
    q.notify("AgentFlow: main is 3 behind origin/main\ndead dispatch: R/X.md is still In progress but run pid 9 is gone")
    assert sent == ["dead dispatch: R/X.md is still In progress but run pid 9 is gone"]


def test_flow_never_dispatches_from_a_checkout_behind_origin(tmp_path):
    from types import SimpleNamespace
    from agentflow_loop import levels
    calls = []
    s = SimpleNamespace(state_dir=tmp_path, pulse=SimpleNamespace(auto_update=False), specialists={},
                        log_file=tmp_path / "agentflow.log")
    seams = SimpleNamespace(notifier=lambda st: SimpleNamespace(notify=lambda t, urgent=False: "sent"),
                            watch=lambda st, n: {"behind": {"origin": 3}},
                            deps=lambda st: calls.append("deps"))
    out = levels.flow(s, {}, levels.datetime.now(), seams)
    assert "behind origin" in out["skipped"] and calls == []


def test_a_host_port_watch_probes_that_address(tmp_path):
    """The mailbox hub binds the tailnet IP, not 127.0.0.1: "host:port" watches it."""
    notes = Notes()
    st_ = s(tmp_path, pulse=config.Pulse(ports=(("mailbox hub", "100.64.10.1:8789"),)))
    seen, up = [], {"v": True}
    sm = seams(port_open=lambda port: seen.append(port) or up["v"], notifier=lambda settings: notes)
    state = {}
    levels.liveness(st_, state, NOW, sm)
    up["v"] = False
    levels.liveness(st_, state, NOW + timedelta(minutes=2), sm)
    assert seen == ["100.64.10.1:8789"] * 2
    assert "nothing answers on 100.64.10.1:8789" in notes.lines[0]
    assert levels._address("100.64.10.1:8789") == ("100.64.10.1", 8789)
    assert levels._address(8787) == ("127.0.0.1", 8787)


# --- auto-gaming hysteresis (Gaming_Power_Mode_Directive) -------------------------
#
# The probe is seam-injected; power.json is a real file under tmp_path's state_dir.


def _gaming(tmp_path, **power_kw):
    cfg = {"auto_gaming": True}
    cfg.update(power_kw)
    return s(tmp_path, power=cfg)


def _probe(active):
    return lambda settings: (active, "fullscreen (QUNS=3)" if active else "no signal")


def test_auto_gaming_off_never_calls_the_probe(tmp_path):
    st_ = s(tmp_path)                                   # no [power] block at all

    def boom(settings):
        raise AssertionError("game_active must not run while auto_gaming is off")

    levels.liveness(st_, {}, NOW, seams(game_active=boom))


def test_detection_held_under_enter_s_does_not_enter(tmp_path):
    st_ = _gaming(tmp_path)
    sm = seams(game_active=_probe(True))
    state = {}
    levels.liveness(st_, state, NOW, sm)
    assert power.current(st_, NOW) == "normal"
    assert state["game"]["active"] is True and state["game"]["since"] == NOW.isoformat()
    levels.liveness(st_, state, NOW + timedelta(seconds=59), sm)
    assert power.current(st_, NOW + timedelta(seconds=59)) == "normal"


def test_detection_held_for_enter_s_enters_gaming_as_auto_detect(tmp_path):
    st_ = _gaming(tmp_path)
    st_.state_dir.mkdir(parents=True, exist_ok=True)
    sm = seams(game_active=_probe(True))
    state = {}
    levels.liveness(st_, state, NOW, sm)
    levels.liveness(st_, state, NOW + timedelta(seconds=61), sm)
    rec = power.read(st_, NOW + timedelta(seconds=61))
    assert rec["mode"] == "gaming" and rec["set_by"] == "auto-detect"
    assert rec["reason"] == "fullscreen (QUNS=3)"
    assert "entering gaming power mode" in st_.log_file.read_text(encoding="utf-8")


def test_clear_held_for_exit_s_restores_normal_and_deletes_power_json(tmp_path):
    st_ = _gaming(tmp_path)
    live = {"active": True}
    sm = seams(game_active=lambda settings: _probe(live["active"])(settings))
    state = {}
    levels.liveness(st_, state, NOW, sm)
    levels.liveness(st_, state, NOW + timedelta(seconds=61), sm)
    assert power.current(st_, NOW + timedelta(seconds=61)) == "gaming"
    live["active"] = False
    t1 = NOW + timedelta(seconds=62)
    levels.liveness(st_, state, t1, sm)                  # clear begins; since resets
    assert power.current(st_, t1) == "gaming"
    levels.liveness(st_, state, t1 + timedelta(seconds=299), sm)
    assert power.current(st_, t1 + timedelta(seconds=299)) == "gaming"   # < exit_s
    levels.liveness(st_, state, t1 + timedelta(seconds=301), sm)
    assert power.current(st_, t1 + timedelta(seconds=301)) == "normal"
    assert not (st_.state_dir / "power.json").exists()


def test_auto_detect_never_overrides_a_manual_mode(tmp_path):
    st_ = _gaming(tmp_path)
    power.set_mode(st_, "low", set_by="robert-claude", now=NOW)
    sm = seams(game_active=_probe(True))
    state = {}
    levels.liveness(st_, state, NOW, sm)
    levels.liveness(st_, state, NOW + timedelta(minutes=10), sm)
    assert power.current(st_, NOW + timedelta(minutes=10)) == "low"


def test_auto_detect_never_overrides_a_manual_overseer_mode(tmp_path):
    """The `not manual` guard is mode-agnostic: a human-set `overseer` record is
    as untouchable by the auto-gaming enter branch as a manual `low`/`gaming`."""
    st_ = _gaming(tmp_path)
    st_.state_dir.mkdir(parents=True, exist_ok=True)
    power.set_mode(st_, "overseer", set_by="cli", now=NOW)
    sm = seams(game_active=_probe(True))
    state = {}
    levels.liveness(st_, state, NOW, sm)
    levels.liveness(st_, state, NOW + timedelta(minutes=10), sm)
    rec = power.read(st_, NOW + timedelta(minutes=10))
    assert rec["mode"] == "overseer" and rec["set_by"] == "cli"
    assert "entering gaming power mode" not in \
        st_.log_file.read_text(encoding="utf-8")


def test_the_exit_branch_only_fires_on_an_auto_detect_record(tmp_path):
    st_ = _gaming(tmp_path)
    power.set_mode(st_, "gaming", set_by="robert-claude", now=NOW)   # manual gaming
    sm = seams(game_active=_probe(False))
    state = {"game": {"active": False, "since": (NOW - timedelta(hours=1)).isoformat(),
                      "reason": "no signal"}}
    levels.liveness(st_, state, NOW, sm)
    assert power.current(st_, NOW) == "gaming"           # a human's gaming is never auto-cleared


def test_the_game_state_key_survives_a_levels_json_reload(tmp_path):
    st_ = s(tmp_path)
    st_.state_dir.mkdir(parents=True, exist_ok=True)
    (st_.state_dir / "levels.json").write_text(
        json.dumps({"game": {"active": True, "since": NOW.isoformat(), "reason": "x"}}),
        encoding="utf-8")
    state = levels._load(st_.state_dir / "levels.json")
    assert state["game"] == {"active": True, "since": NOW.isoformat(), "reason": "x"}


def test_a_detected_game_replaces_a_manual_max_record(tmp_path):
    """Gaming beats max: safety outranks the boost. The auto record names the
    game and what it replaced; clearing goes to normal - a boost Robert walked
    away from never comes back on its own."""
    st_ = _gaming(tmp_path)
    st_.state_dir.mkdir(parents=True, exist_ok=True)
    power.set_mode(st_, "max", for_=timedelta(hours=2), set_by="cli", now=NOW)
    live = {"active": True}
    sm = seams(game_active=lambda settings: _probe(live["active"])(settings))
    state = {}
    levels.liveness(st_, state, NOW, sm)
    levels.liveness(st_, state, NOW + timedelta(seconds=61), sm)
    rec = power.read(st_, NOW + timedelta(seconds=61))
    assert rec["mode"] == "gaming" and rec["set_by"] == "auto-detect"
    assert "fullscreen (QUNS=3)" in rec["reason"] and "(was max until" in rec["reason"]
    log = st_.log_file.read_text(encoding="utf-8")
    assert "replaced a max boost" in log
    live["active"] = False
    t1 = NOW + timedelta(seconds=62)
    levels.liveness(st_, state, t1, sm)                      # clear begins; since resets
    levels.liveness(st_, state, t1 + timedelta(seconds=301), sm)
    assert power.current(st_, t1 + timedelta(seconds=301)) == "normal"
    assert "restoring normal power" in st_.log_file.read_text(encoding="utf-8")


def test_auto_detect_never_overrides_paused_or_a_mode_it_does_not_know(tmp_path):
    """`paused` joins `low` as protected, and a stored record whose mode this
    binary doesn't know (a newer version's mode, the role `overseer` played
    before it landed) is still a human's record - read_raw sees it even though
    read() filters it out."""
    st_ = _gaming(tmp_path)
    power.set_mode(st_, "paused", set_by="robert-claude", now=NOW)
    sm = seams(game_active=_probe(True))
    state = {}
    levels.liveness(st_, state, NOW, sm)
    levels.liveness(st_, state, NOW + timedelta(minutes=10), sm)
    assert power.current(st_, NOW + timedelta(minutes=10)) == "paused"
    power.set_mode(st_, "normal", now=NOW)
    (st_.state_dir / "power.json").write_text(json.dumps(
        {"mode": "stealth", "set_by": "robert-claude", "since": NOW.isoformat()}),
        encoding="utf-8")
    levels.liveness(st_, state, NOW + timedelta(minutes=20), sm)
    levels.liveness(st_, state, NOW + timedelta(minutes=30), sm)
    rec = json.loads((st_.state_dir / "power.json").read_text(encoding="utf-8"))
    assert rec["mode"] == "stealth"                           # untouched, not clobbered


# --- adaptive power in liveness -------------------------------------------------


def _adaptive_power(tmp_path, **power_kw):
    cfg = {"adaptive_enter_s": 60, "adaptive_exit_s": 120,
           "adaptive_floor_free_ram_gb": 4.0, "adaptive_room_free_ram_gb": 8.0,
           "adaptive_pressure_cpu_pct": 80.0, "adaptive_room_cpu_pct": 50.0}
    cfg.update(power_kw)
    st_ = s(tmp_path, power=cfg)
    power.set_mode(st_, "adaptive", set_by="cli", now=NOW)
    return st_


def test_liveness_steps_the_adaptive_mode_on_injected_capacity_signals(tmp_path):
    st_ = _adaptive_power(tmp_path)
    st_.state_dir.mkdir(parents=True, exist_ok=True)
    sm = seams(free_ram=lambda: 3.0, cpu_pct=lambda: 20.0)
    state = {}
    levels.liveness(st_, state, NOW, sm)
    assert power.effective_mode(st_, NOW) == "normal"
    levels.liveness(st_, state, NOW + timedelta(seconds=61), sm)
    rec = power.read(st_, NOW + timedelta(seconds=61))
    assert rec["mode"] == "adaptive" and rec["effective"] == "low"
    assert rec["set_by"] == "cli" and rec["slid_by"] == "auto-adaptive"
    assert "adaptive power sliding normal->low" in \
        st_.log_file.read_text(encoding="utf-8")


def test_liveness_survives_a_failing_adaptive_step(tmp_path, monkeypatch):
    """Corrupted adaptive state must not abort the tick: the failure is logged
    and the mode line after it still runs."""
    st_ = _adaptive_power(tmp_path)
    st_.state_dir.mkdir(parents=True, exist_ok=True)

    def boom(*args, **kwargs):
        raise ValueError("corrupted adaptive state")

    monkeypatch.setattr(power, "adaptive_step", boom)
    out = levels.liveness(st_, {}, NOW, seams(free_ram=lambda: 3.0, cpu_pct=lambda: 20.0))
    assert isinstance(out, dict)
    log = st_.log_file.read_text(encoding="utf-8")
    assert "adaptive power step failed: corrupted adaptive state" in log
    assert "liveness: power=adaptive" in log


def test_liveness_never_probes_adaptive_signals_outside_adaptive(tmp_path):
    st_ = s(tmp_path)

    def boom():
        raise AssertionError("adaptive signals must stay cold outside adaptive")

    levels.liveness(st_, {}, NOW, seams(free_ram=boom, cpu_pct=boom))


def test_the_adaptive_state_key_survives_a_levels_json_reload(tmp_path):
    st_ = s(tmp_path)
    st_.state_dir.mkdir(parents=True, exist_ok=True)
    (st_.state_dir / "levels.json").write_text(
        json.dumps({"adaptive": {"target": "low", "since": NOW.isoformat()}}),
        encoding="utf-8")
    state = levels._load(st_.state_dir / "levels.json")
    assert state["adaptive"] == {"target": "low", "since": NOW.isoformat()}


def test_adaptive_pulse_scheduling_reads_the_effective_overlay(tmp_path):
    st_ = _adaptive_power(tmp_path, adaptive_enter_s=0, adaptive_exit_s=0)
    st_.pulse = config.Pulse(levels=("liveness", "flow", "attention"))
    power.adaptive_step(st_, {}, 8.5, 20.0, NOW)
    assert power.effective_mode(st_, NOW) == "full"
    assert levels.due(st_, {}, NOW) == ["liveness", "flow", "attention"]
    power.adaptive_step(st_, {}, 3.0, 20.0, NOW + timedelta(seconds=1))
    assert power.effective_mode(st_, NOW + timedelta(seconds=1)) == "low"
    assert levels.due(st_, {}, NOW + timedelta(seconds=1)) == ["liveness"]


def test_flow_tightens_to_its_configured_minimum_under_max(tmp_path):
    """Under max the flow sensor schedules at the lo end of [pulse]
    flow_minutes, never below it; the same config under normal still paces lo-hi."""
    st_ = s(tmp_path, pulse=config.Pulse(flow_minutes=(3, 5)))
    state = {}
    levels.schedule(st_, state, "flow", NOW, rand=lambda lo, hi: hi)
    assert (datetime.fromisoformat(state["next"]["flow"]) - NOW) == timedelta(minutes=5)
    power.set_mode(st_, "max", for_=timedelta(hours=2), now=NOW)
    levels.schedule(st_, state, "flow", NOW, rand=lambda lo, hi: hi)
    assert (datetime.fromisoformat(state["next"]["flow"]) - NOW) == timedelta(minutes=3)


# --- report -------------------------------------------------------------------


def test_report_is_an_opt_in_level_due_like_the_others(tmp_path):
    st_ = s(tmp_path, pulse=config.Pulse(levels=("flow", "report")))
    assert levels.due(st_, {}, NOW) == ["flow", "report"]


def test_report_runs_once_a_calendar_day_at_or_after_the_configured_hour(
        tmp_path, monkeypatch):
    from agentflow_loop import daily_report
    st_ = s(tmp_path, pulse=config.Pulse(report_hour_local=7))
    calls = []
    monkeypatch.setattr(daily_report, "run_and_publish",
                        lambda settings, now, seams=None: calls.append(now) or {"wrote": "x"})
    state = {}
    out = levels.report(st_, state, NOW.replace(hour=5), seams())
    assert out["skipped"] == "before 7:00 local" and calls == []
    out = levels.report(st_, state, NOW, seams())
    assert calls == [NOW] and out == {"wrote": "x"}
    assert state["report_sent_date"] == "2026-09-21"
    out = levels.report(st_, state, NOW + timedelta(hours=5), seams())
    assert out["skipped"] == "already sent today" and calls == [NOW]


def test_the_report_sent_date_survives_a_reload(tmp_path):
    path = tmp_path / "levels.json"
    path.write_text(json.dumps({"report_sent_date": "2026-09-21"}), encoding="utf-8")
    assert levels._load(path)["report_sent_date"] == "2026-09-21"


def test_run_runs_and_reschedules_the_report_level(tmp_path, monkeypatch):
    from agentflow_loop import daily_report
    st_ = s(tmp_path, pulse=config.Pulse(levels=("report",)))
    monkeypatch.setattr(daily_report, "run_and_publish",
                        lambda settings, now, seams=None: {"wrote": "x"})
    out = levels.run(st_, NOW, seams=seams())
    assert out["ran"] == ["report"] and out["report"] == {"wrote": "x"}
    state = json.loads((st_.state_dir / "levels.json").read_text(encoding="utf-8"))
    assert state["report_sent_date"] == "2026-09-21" and "report" in state["next"]


# --- the level hard stop: a level that never returns (2026-10-08) -------------


class _Waiter:
    """run_level's spawn seam: runs the target inline (the journal still sees
    its note_step calls), then answers wait() with `done` - 'the level never
    returned' with no thread, no sleep and no real hang. A callable `done` is
    consulted with the timeout: `done=lambda t: t is not None` hangs only the
    levels a cap was configured for. The next pass probes wait(0) for
    liveness - `done=lambda t: t == 0` is an abandoned worker that finished
    on its own between passes."""
    def __init__(self, target, waits, done):
        target()
        self._waits, self._done = waits, done

    def wait(self, timeout_s):
        self._waits.append(timeout_s)
        d = self._done
        return d(timeout_s) if callable(d) else d


def spawn_recording(waits, done=True):
    return lambda target: _Waiter(target, waits, done)


def test_a_hung_level_is_hard_stopped_and_the_pulse_moves_on(tmp_path, monkeypatch):
    """[pulse] level_hard_stop_s: a level that never returns inside its window
    is abandoned - logged 'hard-stopped after <s>s at step <step>', recorded as
    {"error": "hard-stopped"}, rescheduled like any other pass, and the next
    due level still runs in the same pulse."""
    st_ = s(tmp_path, pulse=config.Pulse(levels=("flow", "full"),
                                         level_hard_stop_s={"flow": 300}))
    clock = {"t": 0.0}

    def hung(settings, state, now, sm, budget):
        tick_watchdog.note_step("watch")
        clock["t"] = 400.0                 # the stall: 400s of clock inside one step
        return {"watched": True}

    monkeypatch.setitem(levels._LEVELS, "flow", hung)
    waits = []
    out = levels.run(st_, NOW, seams=seams(
        monotonic=lambda: clock["t"],
        # flow's cap is real; an uncapped wait (None) can never time out
        spawn_level=spawn_recording(waits, done=lambda t: t is None)))
    assert out["flow"] == {"error": "hard-stopped", "step": "watch"}
    assert out["full"] == {"spawned": True}            # the next level still ran
    assert waits == [300.0, 30.0, None]                # capped flow + grace, uncapped full
    assert "level flow hard-stopped after 400s at step watch" in \
        st_.log_file.read_text(encoding="utf-8")
    state = json.loads((st_.state_dir / "levels.json").read_text(encoding="utf-8"))
    assert state["hard_stops"]["flow"]["streak"] == 1
    assert state["hard_stops"]["flow"]["step"] == "watch"
    assert "flow" in state["next"] and "full" in state["next"]   # rescheduled


def test_step_kill_grace_zero_is_configured_through_the_pulse_knob(tmp_path, monkeypatch):
    """[pulse] step_kill_grace_s is a real knob: 0 means the timeout is followed
    by the registry sweep immediately, with no second worker wait. The missing-knob
    default is the 30s grace the hard-stop test above records."""
    st_ = s(tmp_path, pulse=config.Pulse(levels=("flow",),
                                         level_hard_stop_s={"flow": 10},
                                         step_kill_grace_s=0))
    monkeypatch.setitem(levels._LEVELS, "flow",
                        lambda settings, state, now, sm, budget: {"ok": True})
    waits = []
    out = levels.run(st_, NOW, seams=seams(
        spawn_level=spawn_recording(waits, done=lambda t: t is None)))
    assert out["flow"] == {"error": "hard-stopped", "step": "start"}
    assert waits == [10.0]


def test_the_new_kill_and_publish_knobs_default_through_the_config_readers():
    assert config._pulse({}).step_kill_grace_s == 30
    assert config._pulse({"step_kill_grace_s": 0}).step_kill_grace_s == 0
    assert config._read_collective_publish_budget_s({}) == 120
    assert config._read_collective_publish_budget_s(
        {"collective": {"publish_budget_s": 45}}) == 45


def test_the_collective_publish_is_bounded_by_its_configured_budget(tmp_path, monkeypatch):
    """[collective] publish_budget_s bounds the inline publish even on flow's
    early-return paths: a publish whose worker never reports done is abandoned at
    the configured budget, then waited once more for the configured kill grace."""
    st_ = s(tmp_path,
            pulse=config.Pulse(step_kill_grace_s=4),
            collective={"enabled": True, "publish_budget_s": 60})
    class LiveChild:
        pid = 6161
        started = 500.0

        def poll(self):
            return None

    def publish(settings, now, sm_):
        hard_stop.register_child(LiveChild())
        return {"published": True}

    kills = []
    monkeypatch.setattr(levels.collective, "publish_if_changed", publish)
    monkeypatch.setattr(hard_stop, "_pid_alive",
                        lambda pid, started=None: pid == 6161 and started == 500.0)
    monkeypatch.setattr(hard_stop, "_kill_tree", kills.append)
    waits = []
    sm = seams(monotonic=lambda: 0.0,
               spawn_step=spawn_recording(waits, done=False))
    out = {}
    levels._publish_collective(st_, NOW, sm, out)
    assert waits == [60.0, 4.0]
    assert kills == [6161]
    assert out["collective"]["error"].startswith("over 60s")
    assert "abandoned" in out["collective"]["error"]


def test_an_early_flow_return_still_bounds_the_collective_publish(tmp_path, monkeypatch):
    """The pre-watchdog return paths are the ones the knob exists for: a missing
    accounts-ok stamp returns early, yet the inline publish still goes through
    run_level and abandons at publish_budget_s."""
    st_ = s(tmp_path,
            pulse=config.Pulse(step_kill_grace_s=4),
            collective={"enabled": True, "publish_budget_s": 45})

    def tier2(settings, sm, budget, out, steps, **kw):
        out["watch"] = {"behind": {}}
        return []

    monkeypatch.setattr(levels, "_run_tier2", tier2)
    monkeypatch.setattr(levels.collective, "publish_if_changed",
                        lambda settings, now, sm_: {"published": True})
    waits = []
    sm = seams(monotonic=lambda: 0.0,
               spawn_step=spawn_recording(waits, done=False))
    out = levels.flow(st_, {}, NOW, sm)
    assert out["skipped"].startswith("no recent account check")
    # the account check's own bounded run (accounts_stamp, every power mode),
    # then the publish's: each its budget, then the install's kill grace
    assert waits == [20.0, 4.0, 45.0, 4.0]
    assert "over 45s" in out["collective"]["error"]


def test_the_collective_publish_budget_defaults_to_120(tmp_path, monkeypatch):
    st_ = s(tmp_path, collective={"enabled": True})
    monkeypatch.setattr(levels.collective, "publish_if_changed",
                        lambda settings, now, sm: {"published": True})
    waits = []
    sm = seams(monotonic=lambda: 0.0,
               spawn_step=spawn_recording(waits, done=False))
    out = {}
    levels._publish_collective(st_, NOW, sm, out)
    assert waits == [120.0, 30.0]


def test_two_hard_stops_in_a_row_surface_as_a_doctor_finding(tmp_path, monkeypatch):
    """levels.json's hard_stops streak survives the reload between passes; at
    two in a row the doctor names the level and the step it hung in."""
    st_ = s(tmp_path, pulse=config.Pulse(levels=("flow",),
                                         level_hard_stop_s={"flow": 10}))

    def hung(settings, state, now, sm, budget):
        tick_watchdog.note_step("watch")
        return {}

    monkeypatch.setitem(levels._LEVELS, "flow", hung)
    # done=t==0: each pass's worker times out its real wait, then answers the
    # next pass's wait(0) liveness probe 'gone' - the abandoned worker
    # finished on its own, so the next pass may spawn again.
    sm = seams(spawn_level=spawn_recording([], done=lambda t: t == 0))
    levels.run(st_, NOW, seams=sm)
    assert hard_stop.doctor_checks(st_) == []                       # one is a blip
    levels.run(st_, NOW + timedelta(minutes=10), seams=sm)
    assert hard_stop.doctor_checks(st_) == [
        (False, "level flow hard-stopped twice at step watch")]


def test_a_still_running_level_skips_the_pass_instead_of_stacking(tmp_path, monkeypatch):
    """The hard stop abandons, never kills: a level whose previous worker is
    still alive gets its pass skipped ('level <name> still running, pass
    skipped') and rescheduled - no second worker is spawned, and a skip is
    not a hard stop so the streak is untouched (2026-11-15 pileup)."""
    st_ = s(tmp_path, pulse=config.Pulse(levels=("flow",),
                                         level_hard_stop_s={"flow": 10}))

    def hung(settings, state, now, sm, budget):
        tick_watchdog.note_step("watch")
        return {}

    monkeypatch.setitem(levels._LEVELS, "flow", hung)
    spawned = []

    def fake_spawn(target):
        spawned.append(target)
        return _Waiter(target, [], False)             # alive at every probe

    sm = seams(spawn_level=fake_spawn)
    out = levels.run(st_, NOW, seams=sm)
    assert out["flow"] == {"error": "hard-stopped", "step": "watch"}
    out = levels.run(st_, NOW + timedelta(minutes=10), seams=sm)
    assert out["flow"] == {"skipped": "still running"}
    assert out["ran"] == ["flow"]
    assert len(spawned) == 1                           # no second worker
    assert "level flow still running, pass skipped" in \
        st_.log_file.read_text(encoding="utf-8")
    state = json.loads((st_.state_dir / "levels.json").read_text(encoding="utf-8"))
    assert state["hard_stops"]["flow"]["streak"] == 1  # the skip touched nothing
    assert "flow" in state["next"]                     # still rescheduled


def test_the_level_runs_again_once_the_abandoned_worker_finishes(tmp_path, monkeypatch):
    """A skipped pass is the pileup's off-ramp, not a new gate: once the
    abandoned worker is gone the level spawns and returns like any pass, and
    the return clears the hard-stop streak as before."""
    st_ = s(tmp_path, pulse=config.Pulse(levels=("flow",),
                                         level_hard_stop_s={"flow": 10}))
    monkeypatch.setitem(levels._LEVELS, "flow",
                        lambda settings, state, now, sm, budget: {"ok": True})
    spawned = []

    def fake_spawn(target):
        # worker 1 times out its real wait then reports 'gone' to the next
        # pass's wait(0) probe; worker 2 finishes inside its cap.
        done = (lambda t: t == 0) if not spawned else True
        w = _Waiter(target, [], done)
        spawned.append(w)
        return w

    sm = seams(spawn_level=fake_spawn)
    levels.run(st_, NOW, seams=sm)
    state = json.loads((st_.state_dir / "levels.json").read_text(encoding="utf-8"))
    assert state["hard_stops"]["flow"]["streak"] == 1
    out = levels.run(st_, NOW + timedelta(minutes=10), seams=sm)
    assert out["flow"] == {"ok": True}
    assert len(spawned) == 2
    state = json.loads((st_.state_dir / "levels.json").read_text(encoding="utf-8"))
    assert state["hard_stops"] == {}                   # the return cleared it


def test_a_permanently_skipped_level_stops_being_silent(tmp_path, monkeypatch):
    """The reviewer's freeze: a level whose worker NEVER returns is skipped
    every pass, so the hard-stop streak sits at 1 forever - no doctor row, no
    digest line, no escalation. The skip ledger (state["skipped"]) is the
    fix: at hard_stop.SKIP_FINDING the doctor names it, the digest prints a
    row, and the ESCALATE_AT counts notify - while the streak stays 1."""
    st_ = s(tmp_path, pulse=config.Pulse(levels=("flow",),
                                         level_hard_stop_s={"flow": 10}))
    monkeypatch.setitem(levels._LEVELS, "flow",
                        lambda settings, state, now, sm, budget: {"ok": True})
    notes = Notes()

    def fake_spawn(target):
        return _Waiter(target, [], False)             # alive at every probe

    sm = seams(spawn_level=fake_spawn, notifier=lambda settings: notes)
    out = levels.run(st_, NOW, seams=sm)               # the one hard stop
    assert out["flow"] == {"error": "hard-stopped", "step": "start"}
    for i in range(1, hard_stop.SKIP_FINDING + 1):
        out = levels.run(st_, NOW + timedelta(minutes=10 * i), seams=sm)
        assert out["flow"] == {"skipped": "still running"}
    state = json.loads((st_.state_dir / "levels.json").read_text(encoding="utf-8"))
    assert state["hard_stops"]["flow"]["streak"] == 1  # frozen, as before
    assert state["skipped"]["flow"]["count"] == hard_stop.SKIP_FINDING
    assert hard_stop.doctor_checks(st_) == [
        (False, f"level flow skipped {hard_stop.SKIP_FINDING} passes in a "
                "row - previous worker still running")]
    assert hard_stop.digest_lines(st_) == [
        f"skipped: flow x{hard_stop.SKIP_FINDING} (worker still running)"]
    # SKIP_FINDING == ESCALATE_AT[0]: the third skip paged once, urgently.
    assert notes.lines == [
        f"level flow skipped {hard_stop.SKIP_FINDING} passes in a row - "
        "worker still running since " + state["skipped"]["flow"]["first_at"]]


def test_the_skip_count_clears_once_the_level_runs_again(tmp_path, monkeypatch):
    """The skip ledger is a streak, not a scar: the pass after the abandoned
    worker finally exits runs the level for real and drops the count, so a
    recovered level leaves no stale doctor row behind."""
    st_ = s(tmp_path, pulse=config.Pulse(levels=("flow",),
                                         level_hard_stop_s={"flow": 10}))
    monkeypatch.setitem(levels._LEVELS, "flow",
                        lambda settings, state, now, sm, budget: {"ok": True})
    probes = {"n": 0}
    spawned = []

    def done(t):
        if t == 0:                        # the next pass's liveness probe
            probes["n"] += 1
            return probes["n"] > 2         # alive for two skips, gone on the third
        return False                       # the hard-stop wait never finishes

    def fake_spawn(target):
        # worker 1 hangs then exits after two skip probes; worker 2 (the
        # level finally running again) finishes inside its cap.
        w = _Waiter(target, [], done if not spawned else True)
        spawned.append(w)
        return w

    sm = seams(spawn_level=fake_spawn)
    levels.run(st_, NOW, seams=sm)                    # hard stop
    levels.run(st_, NOW + timedelta(minutes=10), seams=sm)   # skip 1
    levels.run(st_, NOW + timedelta(minutes=20), seams=sm)   # skip 2
    state = json.loads((st_.state_dir / "levels.json").read_text(encoding="utf-8"))
    assert state["skipped"]["flow"]["count"] == 2
    out = levels.run(st_, NOW + timedelta(minutes=30), seams=sm)
    assert out["flow"] == {"ok": True}                # the level ran again
    state = json.loads((st_.state_dir / "levels.json").read_text(encoding="utf-8"))
    assert "skipped" not in state or state["skipped"] == {}


def test_a_queue_row_hard_stop_rolls_back_the_pending_dispatch(tmp_path, monkeypatch):
    """A level killed at step 'queue row <file>' died inside that row's work -
    if a dispatch-pending marker survives for the file, rollback_if_pending
    unclaims it before the phantom can hold a WIP slot (Dispatch_Atomic)."""
    st_ = s(tmp_path, pulse=config.Pulse(levels=("flow",),
                                         level_hard_stop_s={"flow": 10}))
    def hung(settings, state, now, sm, budget):
        tick_watchdog.note_step("queue row Phase_1_Directive.md")
        return {}
    monkeypatch.setitem(levels._LEVELS, "flow", hung)
    from directive_queue_mcp import dispatch_txn
    calls = []
    monkeypatch.setattr(dispatch_txn, "sweep",
                        lambda sd, now=None, runs=None, workspace=None: [])
    monkeypatch.setattr(dispatch_txn, "rollback_if_pending",
                        lambda sd, file, **kw: calls.append((sd, file)) or [])
    out = levels.run(st_, NOW, seams=seams(spawn_level=spawn_recording([], done=False)))
    assert out["flow"] == {"error": "hard-stopped",
                           "step": "queue row Phase_1_Directive.md"}
    assert calls == [(st_.state_dir, "Phase_1_Directive.md")]


def test_every_tick_sweeps_stale_dispatch_markers(tmp_path, monkeypatch):
    """The sweep runs on every pulse pass, not just at a hard stop - a marker
    a killed _dispatch left stale gets rolled back or dropped on sight."""
    st_ = s(tmp_path, pulse=config.Pulse(levels=("flow",)))
    from directive_queue_mcp import dispatch_txn
    seen = []
    monkeypatch.setattr(dispatch_txn, "sweep",
                        lambda sd, now=None, runs=None, workspace=None:
                            seen.append((sd, workspace)) or [])
    levels.run(st_, NOW, seams=seams(spawn_level=spawn_recording([])))
    assert seen == [(st_.state_dir, st_.workspace)]


def test_a_returning_level_clears_its_hard_stop_streak(tmp_path, monkeypatch):
    st_ = s(tmp_path, pulse=config.Pulse(levels=("flow",),
                                         level_hard_stop_s={"flow": 10}))
    monkeypatch.setitem(levels._LEVELS, "flow",
                        lambda settings, state, now, sm, budget: {"ok": True})
    st_.state_dir.mkdir(parents=True, exist_ok=True)
    (st_.state_dir / "levels.json").write_text(json.dumps(
        {"hard_stops": {"flow": {"streak": 2, "step": "watch",
                                 "at": NOW.isoformat()}}}), encoding="utf-8")
    levels.run(st_, NOW, seams=seams(spawn_level=spawn_recording([])))
    state = json.loads((st_.state_dir / "levels.json").read_text(encoding="utf-8"))
    assert state["hard_stops"] == {}


@pytest.mark.parametrize("stops", [{}, {"flow": 0}])
def test_a_level_without_a_hard_stop_is_never_abandoned(tmp_path, monkeypatch, stops):
    """'not listed' and '0' both mean no cap: the worker is waited on forever,
    never abandoned mid-run."""
    st_ = s(tmp_path, pulse=config.Pulse(levels=("flow",), level_hard_stop_s=stops))
    waits = []
    out = levels.run(st_, NOW, seams=seams(spawn_level=spawn_recording(waits)))
    assert waits == [None] and out["ran"] == ["flow"]


def test_a_slow_level_logs_its_slowest_steps(tmp_path, monkeypatch):
    """A level over ten seconds logs 'level <name> took <s>s; slowest steps:
    ...' - the step names come from the same journal a hard stop reads."""
    st_ = s(tmp_path, pulse=config.Pulse(levels=("flow",)))
    clock = {"t": 0.0}

    def slow(settings, state, now, sm, budget):
        clock["t"] = 20.0
        tick_watchdog.note_step("watch")
        clock["t"] = 25.0
        return {"watch": {"ok": True}}

    monkeypatch.setitem(levels._LEVELS, "flow", slow)
    levels.run(st_, NOW, seams=seams(monotonic=lambda: clock["t"],
                                     spawn_level=spawn_recording([])))
    log = st_.log_file.read_text(encoding="utf-8")
    assert "level flow took 25s" in log and "slowest steps" in log
    assert "start 20s" in log and "watch 5s" in log


def test_a_fast_level_logs_no_slowest_steps_line(tmp_path, monkeypatch):
    st_ = s(tmp_path, pulse=config.Pulse(levels=("flow",)))
    clock = {"t": 0.0}

    def quick(settings, state, now, sm, budget):
        clock["t"] = 3.0
        return {"watch": {"ok": True}}

    monkeypatch.setitem(levels._LEVELS, "flow", quick)
    levels.run(st_, NOW, seams=seams(monotonic=lambda: clock["t"],
                                     spawn_level=spawn_recording([])))
    log = st_.log_file.read_text(encoding="utf-8") if st_.log_file.exists() else ""
    assert "slowest steps" not in log and "took " not in log


def test_a_returning_workers_state_writes_merge_back(tmp_path, monkeypatch):
    """The worker runs on a deepcopy of the pulse state, merged back when the
    level returns: a level that writes into its `state` argument still lands
    in levels.json exactly as before."""
    st_ = s(tmp_path, pulse=config.Pulse(levels=("flow",)))

    def flow(settings, state, now, sm, budget):
        state.setdefault("ports", {})["x"] = "up"
        return {"ok": True}

    monkeypatch.setitem(levels._LEVELS, "flow", flow)
    out = levels.run(st_, NOW, seams=seams(spawn_level=spawn_recording([])))
    assert out["flow"] == {"ok": True}
    state = json.loads((st_.state_dir / "levels.json").read_text(encoding="utf-8"))
    assert state["ports"]["x"] == "up"


def test_a_hard_stopped_workers_late_writes_never_reach_the_live_state(tmp_path, monkeypatch):
    """The abandoned worker holds only its discarded deepcopy: writes it makes
    after the hard stop (or mid-`_save`, the torn-read case) can never leak
    into levels.json - the file carries the pulse thread's own bookkeeping."""
    st_ = s(tmp_path, pulse=config.Pulse(levels=("flow", "full"),
                                         level_hard_stop_s={"flow": 10}))
    entered, release, wrote = threading.Event(), threading.Event(), threading.Event()
    held = {}

    def hung(settings, state, now, sm, budget):
        held["state"] = state                       # the worker's own copy
        entered.set()
        release.wait(10)                            # still busy when the cap trips
        state["leaked"] = True                      # the late write, mid-pulse
        state.setdefault("next", {})["flow"] = "corrupt"
        wrote.set()

    monkeypatch.setitem(levels._LEVELS, "flow", hung)
    workers = []

    def spawn(target):
        class _W:
            def __init__(self):
                self.thread = threading.Thread(target=target, daemon=True)
                self.thread.start()

            def wait(self, timeout_s):
                if timeout_s is None:               # uncapped levels finish for real
                    self.thread.join(10)
                    return not self.thread.is_alive()
                entered.wait(10)                    # flow's worker is mid-run
                release.set()                       # the cap trips; it writes late
                return False
        w = _W()
        workers.append(w)
        return w

    real_save = levels._save

    def save(path, state):
        wrote.wait(10)          # the abandoned worker's late write lands first;
        real_save(path, state)  # a shared dict would now be dumped with it
    monkeypatch.setattr(levels, "_save", save)

    out = levels.run(st_, NOW, seams=seams(spawn_level=spawn))
    assert out["flow"] == {"error": "hard-stopped", "step": "start"}
    assert out["full"] == {"spawned": True}               # the pulse moved on
    assert wrote.wait(10)
    workers[0].thread.join(10)
    state = json.loads((st_.state_dir / "levels.json").read_text(encoding="utf-8"))
    assert "leaked" not in state
    assert state["hard_stops"]["flow"]["streak"] == 1     # the pulse's own bookkeeping
    assert state["next"]["flow"] != "corrupt"


# --- Flow_Budget_Squeeze: the flow-budget record and the slow queue push -------


def test_every_flow_pass_is_recorded_hard_stopped_or_not(tmp_path, monkeypatch):
    st_ = s(tmp_path, pulse=config.Pulse(levels=("flow",),
                                         level_hard_stop_s={"flow": 300}))
    clock = {"t": 0.0}

    def normal(settings, state, now, sm, budget):
        tick_watchdog.note_step("queue maintenance")
        clock["t"] += 12.0
        return {}

    def hung(settings, state, now, sm, budget):
        tick_watchdog.note_step("review_pr")
        clock["t"] += 400.0
        return {}

    def run(fn, done, now=NOW):
        monkeypatch.setitem(levels._LEVELS, "flow", fn)
        levels._LIVE_WORKERS.clear()
        levels.run(st_, now, seams=seams(
            monotonic=lambda: clock["t"],
            spawn_level=spawn_recording([], done=done)))
        return json.loads((st_.state_dir / "levels.json").read_text(encoding="utf-8"))

    state = run(normal, True)
    [first] = state["flow_budget"]["history"]
    assert first["hard_stopped"] is False and first["elapsed_s"] == 12.0
    assert first["steps"][0] == ["queue maintenance", 12.0]
    state = run(hung, lambda t: t is None, now=NOW + timedelta(days=1))
    last = state["flow_budget"]["history"][-1]
    assert len(state["flow_budget"]["history"]) == 2
    assert last["hard_stopped"] is True and last["step"] == "review_pr"
    assert state["hard_stops"]["flow"]["step"] == "review_pr"


def test_full_pushes_slow_hook_repos_after_the_spawn_and_a_failure_never_stops_it(
        tmp_path, monkeypatch):
    from directive_queue_mcp import store
    order = []
    monkeypatch.setattr(store, "pending_repos", lambda: ["/some/repo"])
    monkeypatch.setattr(store, "flush_pending",
                        lambda **kw: order.append(("flush", kw["lane"])) or
                        {"pushed": ["/some/repo"], "pending": [], "dropped": 0})
    out = levels.full(s(tmp_path), {}, NOW,
                      seams(spawn_tick=lambda: order.append("spawn")))
    assert order == ["spawn", ("flush", "full")]
    assert out["spawned"] is True and out["queue_push"]["pushed"] == ["/some/repo"]

    def boom(**kw):
        raise RuntimeError("remote down")

    monkeypatch.setattr(store, "flush_pending", boom)
    order.clear()
    out = levels.full(s(tmp_path), {}, NOW,
                      seams(spawn_tick=lambda: order.append("spawn")))
    assert order == ["spawn"] and out["spawned"] is True
    assert out["queue_push"] == {"error": "remote down"}


def test_a_failing_flow_budget_record_never_replaces_the_level_result(tmp_path, monkeypatch):
    from agentflow_loop import flow_budget

    def boom(*a, **k):
        raise RuntimeError("history write failed")

    monkeypatch.setattr(flow_budget, "record_flow", boom)
    monkeypatch.setitem(levels._LEVELS, "flow", lambda *a: {"dispatched": ["R/X.md"]})
    st_ = s(tmp_path, pulse=config.Pulse(levels=("flow",)))
    out = levels.run(st_, NOW, seams=seams())
    assert out["flow"] == {"dispatched": ["R/X.md"]}
    assert "flow budget record failed: history write failed" in \
        st_.log_file.read_text(encoding="utf-8")


def test_a_hard_stop_at_a_non_row_step_is_unchanged_and_off_adds_no_prologue(tmp_path):
    """Flow_Tail_Guarantee: the level hard-stop branch still names the step and
    no row rollback runs for a non-row step; flow_slices 'off' never marks a
    prologue step in the journal."""
    st_ = s(tmp_path, pulse=config.Pulse(levels=("flow",), flow_slices="off"))
    accounts_ok(st_)

    class Stuck:
        def __init__(self, target):
            target()

        def wait(self, timeout_s):
            return False

    out = levels.run(st_, NOW, seams=seams(spawn_level=Stuck))
    assert out["flow"]["error"] == "hard-stopped"
    state = json.loads((st_.state_dir / "levels.json").read_text())
    assert state["hard_stops"]["flow"]["streak"] == 1
    assert "tail_debt" not in state.get("flow_budget", {})
    assert "prologue" not in (st_.state_dir / "agentflow.log").read_text(encoding="utf-8")
