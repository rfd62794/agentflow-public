"""pulse_steps.lane_sweeps: the detached verify-lane spawn's heavy-gate log
reaches the pulse log - `lane_spawn.spawn` got no `log=`, so a RAM-floor wait
handed heavy_gate.ram_ok a no-op logger and the pulse log said nothing."""

from datetime import datetime
from types import SimpleNamespace

import pytest
from agentflow_loop import resources, steward_spawn, verify_lane
from agentflow_loop.pulse_steps import lane_sweeps

NOW = datetime(2026, 11, 9, 10, 0)


def _free_lane(monkeypatch):
    """The lane's own lock reads free without touching the checkout's real
    QueueLock file - spawn's default probe still runs its acquire/release."""
    monkeypatch.setattr(verify_lane, "try_lock", lambda *a, **k: True)
    monkeypatch.setattr(verify_lane, "release_lock", lambda *a, **k: None)


def _settings(tmp_path):
    sd = tmp_path / "state"
    return SimpleNamespace(name="t", state_dir=sd, log_file=sd / "agentflow.log",
                           verify_lane={"enabled": True})


def test_a_ram_floor_wait_reaches_the_pulse_log(tmp_path, monkeypatch):
    """Real lane_spawn.spawn + the real heavy_gate.ram_ok under the floor
    (free RAM faked to 1.0 GB): the gate's 'waiting' line lands in the tick's
    log file, and nothing spawns."""
    monkeypatch.setattr(resources, "free_ram_gb", lambda: 1.0)
    _free_lane(monkeypatch)
    s = _settings(tmp_path)
    lane_sweeps.lane_sweeps(s, SimpleNamespace(), NOW)
    text = s.log_file.read_text(encoding="utf-8")
    assert "heavy-gate:spawn: waiting: 1.0 GB free, needs 4.0" in text
    assert "verify-lane: worker spawned" not in text


def test_a_spawned_worker_is_still_logged(tmp_path, monkeypatch):
    """The happy path is unchanged: spawn returns True and the step logs it.
    The real worker launch is stubbed - a test never spawns a process."""
    from agentflow_loop import levels
    monkeypatch.setattr(resources, "free_ram_gb", lambda: 20.0)
    started = []
    monkeypatch.setattr(levels, "_spawn_tick",
                        lambda args: started.append(args))
    _free_lane(monkeypatch)
    s = _settings(tmp_path)
    lane_sweeps.lane_sweeps(s, SimpleNamespace(), NOW)
    assert started == [("verify-lane",)]
    text = s.log_file.read_text(encoding="utf-8")
    assert "verify-lane: worker spawned" in text


# --- the steward spawn (on by default, Robert 2026-12-13) --------------------


def _ram():
    return 20.0


def _steward_settings(tmp_path, **block):
    return SimpleNamespace(name="t", state_dir=tmp_path / "state",
                           log_file=tmp_path / "state" / "agentflow.log",
                           steward=block)


@pytest.mark.real_helpers
def test_the_steward_spawns_by_default_then_waits_its_interval(tmp_path):
    started = []
    s = _steward_settings(tmp_path)
    assert steward_spawn.spawn_due(s, NOW, spawn_fn=started.append, free_ram=_ram)
    assert started == [("steward", "run", "--apply")]
    later = NOW.replace(minute=10)
    assert not steward_spawn.spawn_due(s, later, spawn_fn=started.append, free_ram=_ram)
    after = NOW.replace(minute=16)
    assert steward_spawn.spawn_due(s, after, spawn_fn=started.append, free_ram=_ram)
    assert len(started) == 2


@pytest.mark.real_helpers
@pytest.mark.parametrize("block", [{"enabled": False}, {"tick_spawn": False},
                                   {"enabled": 0}])
def test_the_steward_spawn_switches_off(tmp_path, block):
    started = []
    s = _steward_settings(tmp_path, **block)
    assert not steward_spawn.spawn_due(s, NOW, spawn_fn=started.append, free_ram=_ram)
    assert started == []


@pytest.mark.real_helpers
def test_a_bare_namespace_never_spawns_the_steward(tmp_path):
    started = []
    s = SimpleNamespace(state_dir=tmp_path / "state")
    assert not steward_spawn.spawn_due(s, NOW, spawn_fn=started.append, free_ram=_ram)


@pytest.mark.real_helpers
def test_the_tick_step_logs_the_steward_spawn(tmp_path, monkeypatch):
    from agentflow_loop import levels
    started = []
    monkeypatch.setattr(levels, "_spawn_tick", started.append)
    monkeypatch.setattr(resources, "free_ram_gb", lambda: 20.0)
    s = _steward_settings(tmp_path, spawn_every_minutes=5)
    lane_sweeps.lane_sweeps(s, SimpleNamespace(), NOW)
    assert started == [("steward", "run", "--apply")]
    assert "steward: pass spawned" in s.log_file.read_text(encoding="utf-8")


def test_tests_never_start_a_real_steward_pass(tmp_path, helper_launches):
    s = _steward_settings(tmp_path)
    lane_sweeps.lane_sweeps(s, SimpleNamespace(), NOW)
    assert len(helper_launches.for_helper("steward_spawn")) == 1


@pytest.mark.real_helpers
def test_a_running_pass_holds_off_the_next_spawn(tmp_path):
    """The pass's verify can outlive the interval: a held steward lock means
    no second pass, and no stamp, so the next tick tries again."""
    from agentflow_loop import steward_seams
    started = []
    s = _steward_settings(tmp_path)
    held = steward_seams.pass_lock(s)
    assert held.try_acquire()
    try:
        assert not steward_spawn.spawn_due(s, NOW, spawn_fn=started.append,
                                             free_ram=_ram)
        assert not (tmp_path / "state" / steward_spawn.STEWARD_STAMP).exists()
    finally:
        held.release()
    assert steward_spawn.spawn_due(s, NOW, spawn_fn=started.append, free_ram=_ram)
    assert started == [("steward", "run", "--apply")]


@pytest.mark.real_helpers
def test_the_ram_floor_holds_the_steward_spawn(tmp_path):
    started = []
    s = _steward_settings(tmp_path)
    assert not steward_spawn.spawn_due(s, NOW, spawn_fn=started.append,
                                         free_ram=lambda: 1.0)
    assert started == []
