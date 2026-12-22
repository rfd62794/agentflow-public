"""lane_spawn: the tick starts the verify lane / review step detached and
returns - it never holds tick.lock for a suite (2026-10-23 incident)."""

from types import SimpleNamespace

from agentflow_loop import lane_spawn, verify_lane


def _settings(tmp_path):
    return SimpleNamespace(name="t", state_dir=tmp_path)


def test_spawns_once_when_the_lane_lock_is_free(tmp_path):
    started = []
    ok = lane_spawn.spawn(SimpleNamespace(name="t", state_dir=tmp_path), review=False,
                          probe=lambda: True, spawn_fn=lambda args: started.append(args),
                          free_ram=lambda: 20.0)
    assert ok and started == [("verify-lane",)]


def test_review_flag_rides_the_same_worker(tmp_path):
    started = []
    lane_spawn.spawn(SimpleNamespace(name="t", state_dir=tmp_path), review=True,
                     probe=lambda: True, spawn_fn=lambda args: started.append(args),
                     free_ram=lambda: 20.0)
    assert started == [("verify-lane", "--review")]


def test_skips_when_the_lane_lock_is_held(tmp_path):
    started = []
    ok = lane_spawn.spawn(SimpleNamespace(name="t", state_dir=tmp_path), review=True,
                          probe=lambda: False, spawn_fn=lambda args: started.append(args))
    assert not ok and started == []


def test_default_probe_uses_the_lanes_own_lock_and_releases_it(tmp_path, monkeypatch):
    events = []
    monkeypatch.setattr(verify_lane, "try_lock",
                        lambda sd, holder, *a, **k: events.append(("lock", holder)) or True)
    monkeypatch.setattr(verify_lane, "release_lock",
                        lambda sd, holder: events.append(("release", holder)))
    started = []
    assert lane_spawn.spawn(_settings(tmp_path), review=False,
                            spawn_fn=lambda args: started.append(args),
                            free_ram=lambda: 20.0)
    assert events == [("lock", "t"), ("release", "t")] and started == [("verify-lane",)]


def test_default_probe_skips_while_a_worker_holds_the_lock(tmp_path, monkeypatch):
    def _not_ours(*a, **k):
        raise AssertionError("released a lock the tick never took")
    monkeypatch.setattr(verify_lane, "try_lock", lambda *a, **k: False)
    monkeypatch.setattr(verify_lane, "release_lock", _not_ours)
    started = []
    assert not lane_spawn.spawn(_settings(tmp_path), review=True,
                                spawn_fn=lambda args: started.append(args))
    assert started == []


def test_a_probe_that_raises_still_lets_the_workers_lock_decide(tmp_path):
    started = []

    def probe():
        raise OSError("lock dir unreadable")
    assert lane_spawn.spawn(SimpleNamespace(name="t", state_dir=tmp_path), review=False,
                            probe=probe, spawn_fn=lambda args: started.append(args),
                            free_ram=lambda: 20.0)
    assert started == [("verify-lane",)]


def test_cli_review_flag_runs_review_step_after_the_verify_pass(monkeypatch):
    from agentflow_loop import config, levels, review_step
    from agentflow_loop.cli_commands import verify_lane as cmd
    order = []
    monkeypatch.setattr(verify_lane, "main", lambda args: order.append("verify") or 0)
    s = SimpleNamespace(workspace="w", source="s", dispatch_logs="d")
    monkeypatch.setattr(config, "load", lambda *a: s)
    monkeypatch.setattr(cmd, "_export_for_queue", lambda settings: None, raising=False)
    monkeypatch.setattr(levels, "_deps", lambda settings: "deps")
    monkeypatch.setattr(review_step, "run_one",
                        lambda settings, deps, **k: order.append(("review", settings, deps)))
    assert cmd.dispatch(SimpleNamespace(review=True, dry_run=False, config=None)) == 0
    assert order == ["verify", ("review", s, "deps")]
    order.clear()
    assert cmd.dispatch(SimpleNamespace(review=False, dry_run=False, config=None)) == 0
    assert order == ["verify"]


# --- the heavy-gate spawn floor (Pulse_Admission, the 14:46 fix) ----------------


def test_below_the_heavy_floor_no_spawn_fn_is_called(tmp_path):
    started = []
    ok = lane_spawn.spawn(_settings(tmp_path), review=False, probe=lambda: True,
                          spawn_fn=lambda args: started.append(args),
                          free_ram=lambda: 1.4)
    assert not ok and started == []


def test_above_the_heavy_floor_the_spawn_is_unchanged(tmp_path):
    started = []
    ok = lane_spawn.spawn(_settings(tmp_path), review=False, probe=lambda: True,
                          spawn_fn=lambda args: started.append(args),
                          free_ram=lambda: 20.0)
    assert ok and started == [("verify-lane",)]


def test_an_unmeasurable_probe_does_not_spawn(tmp_path):
    def boom():
        raise OSError("no probe")
    started = []
    ok = lane_spawn.spawn(_settings(tmp_path), review=False, probe=lambda: True,
                          spawn_fn=lambda args: started.append(args),
                          free_ram=boom)
    assert not ok and started == []
