"""The janitor and verify lanes on the lane host, the `lane` verb, the tick
gating by [core] flags, the starvation guard and `core up`'s read of the unbuilt
runner. Fakes and temp dirs only: no real janitor pass, suite, ledger, process."""

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import (cli_registry, core_lane, core_lane_steps, core_up,
                            janitor, lane_spawn, verify_lane)
from agentflow_loop.pulse_steps import janitor_step, lane_sweeps

NOW = 1_800_000_000.0


def _settings(tmp_path, **over):
    base = dict(name="t", state_dir=tmp_path / "state", workspace=tmp_path / "ws",
                log_file=tmp_path / "state" / "agentflow.log", core={},
                verify_lane={}, verify={}, janitor={}, source=tmp_path / "a.toml")
    base.update(over)
    return SimpleNamespace(**base)


# --- janitor lane -------------------------------------------------------------


def test_janitor_lane_runs_the_existing_pass_with_the_tick_arguments(tmp_path):
    calls = []

    def fake_pass(settings, now, **kw):
        calls.append((settings, now, kw))
        return {"reaped": ["a"], "errors": [], "deferred": ["x"]}

    st = _settings(tmp_path)
    plan = core_lane_steps.janitor_plan(st, janitor_pass=fake_pass)
    assert [s.name for s in plan.steps] == ["janitor"]
    detail = plan.steps[0].fn()
    assert len(calls) == 1 and calls[0][0] is st
    assert isinstance(calls[0][1], datetime) and calls[0][2] == {"dry_run": None}
    assert detail == {"reaped": 1, "errors": 0, "deferred": 1}


def test_janitor_deadline_covers_a_full_paced_pass_only_when_pace_is_enabled(tmp_path):
    off = core_lane_steps.janitor_plan(_settings(tmp_path, janitor={"pass_budget_s": 90}))
    assert off.steps[0].deadline_s == 180                      # unchanged without pace
    on = core_lane_steps.janitor_plan(_settings(
        tmp_path, janitor={"pass_budget_s": 90, "pace": {"enabled": True}}))
    assert on.steps[0].deadline_s == 360                       # ceiling 300 + 60
    custom = core_lane_steps.janitor_plan(_settings(
        tmp_path, janitor={"pass_budget_s": 90,
                           "pace": {"enabled": True, "ceiling_s": 120}}))
    assert custom.steps[0].deadline_s == 180                   # max(budget*2, 120+60)
    huge = core_lane_steps.janitor_plan(_settings(
        tmp_path, janitor={"pass_budget_s": 90, "pace": {"enabled": True, "ceiling_s": 9999}}))
    assert huge.steps[0].deadline_s == 360                     # ceiling hard-clamped to 300
    nocap = core_lane_steps.janitor_plan(_settings(
        tmp_path, janitor={"pass_budget_s": 0, "pace": {"enabled": True}}))
    assert nocap.steps[0].deadline_s == core_lane_steps.JANITOR_NO_BUDGET_DEADLINE_S


def test_janitor_deadline_scales_with_the_pass_budget(tmp_path):
    big = core_lane_steps.janitor_plan(_settings(tmp_path, janitor={"pass_budget_s": 400}))
    zero = core_lane_steps.janitor_plan(_settings(tmp_path, janitor={"pass_budget_s": 0}))
    assert big.steps[0].deadline_s == 800
    assert zero.steps[0].deadline_s == core_lane_steps.JANITOR_NO_BUDGET_DEADLINE_S


# --- verify lane ---------------------------------------------------------------


def test_verify_lane_idle_when_neither_opt_in_is_set(tmp_path, monkeypatch):
    monkeypatch.setattr(verify_lane, "run_one", lambda *a, **k: pytest.fail("ran"))
    plan = core_lane_steps.verify_plan(_settings(tmp_path))
    assert [s.name for s in plan.steps] == ["requests", "verify"]
    assert plan.steps[1].fn() == {"idle": "no verify opt-in"}


def test_verify_lane_calls_the_same_entry_the_tick_worker_calls(tmp_path, monkeypatch):
    """Ordering, admission and the governor live in verify_lane.run_one: the lane
    must reach it with exactly the arguments `agentflow verify-lane` (the tick's
    detached worker) uses."""
    seen = []
    monkeypatch.setattr(verify_lane, "run_one",
                        lambda *a, **k: seen.append((a, k)) or
                        {"repo": "r", "branch": "b", "sha": "a" * 40, "outcome": "safe"})
    st = _settings(tmp_path, verify={"accept_requests": True})
    from agentflow_loop import config
    monkeypatch.setattr(config, "load", lambda *a, **k: st)
    plan = core_lane_steps.verify_plan(st)
    detail = plan.steps[1].fn()
    from agentflow_loop.cli_commands import verify_lane as cmd
    cmd_args = SimpleNamespace(dry_run=False, review=False, config=None)
    assert verify_lane.main(cmd_args) == 0
    assert len(seen) == 2 and seen[0] == seen[1]
    assert seen[0][0] == (Path(st.workspace), st.state_dir, "t")
    assert seen[0][1] == {"settings": st}
    assert detail == {"repo": "r", "branch": "b", "outcome": "safe"}


def test_review_step_only_when_review_is_on(tmp_path):
    on = core_lane_steps.verify_plan(
        _settings(tmp_path, verify_lane={"enabled": True, "review": True}))
    off = core_lane_steps.verify_plan(
        _settings(tmp_path, verify_lane={"enabled": True}))
    assert [s.name for s in on.steps] == ["requests", "verify", "review"]
    assert [s.name for s in off.steps] == ["requests", "verify"]


def _ledger(*records):
    return SimpleNamespace(read=lambda: list(records))


def _req(rid, at):
    return {"type": "request", "id": rid, "repo": "r", "requested_at": at, "origin_at": at}


def test_oldest_open_request_measured_from_origin_not_from_this_tick(tmp_path):
    old = datetime.fromtimestamp(NOW - 5000, timezone.utc).isoformat()
    new = datetime.fromtimestamp(NOW - 100, timezone.utc).isoformat()
    claimed = {"type": "claim", "id": "c1", "install": "x", "at": old}
    got = core_lane_steps.oldest_open_request(
        _ledger(_req("c1", old), claimed, _req("a", new), _req("b", old)))
    assert got["id"] == "b" and got["open"] == 2
    assert abs(got["at"] - (NOW - 5000)) < 1


def test_requests_step_feeds_the_heartbeat_age_which_keeps_growing(tmp_path):
    old = datetime.fromtimestamp(NOW - 600, timezone.utc).isoformat()
    plan = core_lane_steps.verify_plan(
        _settings(tmp_path, verify={"accept_requests": True}),
        ledger=_ledger(_req("a", old)))
    assert plan.extra(NOW)["oldest_request_age_s"] is None        # not measured yet
    plan.steps[0].fn()                                           # the requests step
    first = plan.extra(NOW)
    assert first["oldest_request_age_s"] == 600 and first["oldest_request_id"] == "a"
    assert first["open_requests"] == 1
    # a verify step that takes an hour (or a slow tick) cannot reset the age
    assert plan.extra(NOW + 3600)["oldest_request_age_s"] == 4200


def test_requests_step_with_no_open_request_reports_zero_open(tmp_path):
    plan = core_lane_steps.verify_plan(
        _settings(tmp_path, verify={"accept_requests": True}), ledger=_ledger())
    plan.steps[0].fn()
    got = plan.extra(NOW)
    assert got["oldest_request_age_s"] is None and got["open_requests"] == 0


def test_requests_step_survives_a_dead_ledger(tmp_path):
    def boom():
        raise OSError("relay down")

    plan = core_lane_steps.verify_plan(
        _settings(tmp_path, verify={"accept_requests": True}),
        ledger=SimpleNamespace(read=boom))
    assert plan.steps[0].fn() == {"ledger": "unreadable"}
    assert plan.extra(NOW)["oldest_request_age_s"] is None


# --- starvation guard (doctor) ---------------------------------------------------


def _write_hb(tmp_path, **fields):
    d = tmp_path / "state" / "lanes"
    d.mkdir(parents=True)
    rec = {"pid": 1, "started": 1.0, "at": datetime.fromtimestamp(NOW, timezone.utc).isoformat(),
           **fields}
    (d / "verify.heartbeat.json").write_text(json.dumps(rec))


def test_doctor_flags_a_request_older_than_the_max_age(tmp_path):
    _write_hb(tmp_path, oldest_request_age_s=7200, oldest_request_id="req-1")
    rows = core_lane_steps.doctor_checks(_settings(tmp_path, core={"verify_request_max_age_s": 3600}),
                                         now=NOW + 5)
    assert len(rows) == 1 and rows[0][0] is False
    assert rows[0][1].startswith("core verify request age:") and "req-1" in rows[0][1]


def test_doctor_ok_under_the_bound_and_silent_without_a_lane(tmp_path):
    _write_hb(tmp_path, oldest_request_age_s=60)
    assert core_lane_steps.doctor_checks(_settings(tmp_path), now=NOW + 5)[0][0] is True
    assert core_lane_steps.doctor_checks(_settings(tmp_path / "other"), now=NOW) == []


def test_doctor_ignores_a_stale_heartbeat(tmp_path):
    _write_hb(tmp_path, oldest_request_age_s=99999)
    assert core_lane_steps.doctor_checks(_settings(tmp_path), now=NOW + 3600) == []


# --- tick gating by flag -------------------------------------------------------------


def _live_lane(tmp_path, monkeypatch, name, alive=True):
    """A lane lock naming a pid + start time, and the identity check answering."""
    lanes = tmp_path / "state" / "lanes"
    lanes.mkdir(parents=True, exist_ok=True)
    (lanes / f"{name}.lock").write_text(json.dumps({"pid": 77, "started": 5.0}))
    from agentflow_loop import state
    monkeypatch.setattr(state, "_pid_alive", lambda pid, started, check=None: alive)


def test_janitor_step_flag_on_live_lane_skips_the_tick_pass(tmp_path, monkeypatch):
    monkeypatch.setattr(janitor, "janitor_pass", lambda *a, **k: pytest.fail("ran in tick"))
    _live_lane(tmp_path, monkeypatch, "janitor")
    assert janitor_step.run(_settings(tmp_path, core={"janitor_lane": True}),
                            datetime(2026, 12, 1), None, 0.0) is False


def test_janitor_step_flag_on_without_a_live_lane_runs_in_the_tick(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(janitor, "janitor_pass", lambda *a, **k: seen.append(1))
    st = _settings(tmp_path, core={"janitor_lane": True})
    assert janitor_step.run(st, datetime(2026, 12, 1), None, 0.0) is True      # no lock
    _live_lane(tmp_path, monkeypatch, "janitor", alive=False)
    assert janitor_step.run(st, datetime(2026, 12, 1), None, 0.0) is True      # dead lane
    assert len(seen) == 2


def test_janitor_flag_off_with_a_live_lane_still_runs_in_the_tick(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(janitor, "janitor_pass", lambda *a, **k: seen.append(1))
    _live_lane(tmp_path, monkeypatch, "janitor")
    assert janitor_step.run(_settings(tmp_path), datetime(2026, 12, 1), None, 0.0) is True
    assert seen == [1]


def test_janitor_pass_is_single_flight_across_tick_and_lane(tmp_path, monkeypatch):
    """The handover window: a tick pass already running when the lane starts (or
    the reverse) must not double-run the janitor - the second one steps aside."""
    st = _settings(tmp_path)
    inner = []

    def tick_pass(*a, **k):
        # the lane's step fires while the tick's pass is still inside janitor_pass
        plan = core_lane_steps.janitor_plan(st, janitor_pass=lambda *a, **k: inner.append(1))
        inner.append(plan.steps[0].fn())

    monkeypatch.setattr(janitor, "janitor_pass", tick_pass)
    assert janitor_step.run(st, datetime(2026, 12, 1), None, 0.0) is True
    assert inner == [{"busy": 1}]                  # the lane step ran nothing
    # and the lock is released afterwards: the lane's next pass runs
    plan = core_lane_steps.janitor_plan(st, janitor_pass=lambda *a, **k: {"reaped": ["a"]})
    assert plan.steps[0].fn()["reaped"] == 1


@pytest.mark.parametrize("core", [{}, {"janitor_lane": False}, {"verify_lane": True}])
def test_janitor_step_flag_off_is_todays_call(tmp_path, monkeypatch, core):
    seen = []
    monkeypatch.setattr(janitor, "janitor_pass", lambda *a, **k: seen.append((a, k)))
    st = _settings(tmp_path, core=core)
    now = datetime(2026, 12, 1)
    assert janitor_step.run(st, now, None, 10.0) is True
    assert seen == [((st, now), {"dry_run": None, "budget_s": 200.0})]


def _lane_sweep_spawns(monkeypatch, st):
    spawned = []
    monkeypatch.setattr(lane_spawn, "spawn", lambda s, **k: spawned.append(k) or True)
    lane_sweeps.lane_sweeps(st, SimpleNamespace(), datetime(2026, 12, 1))
    return spawned


def test_verify_spawn_flag_on_is_skipped_flag_off_unchanged(tmp_path, monkeypatch):
    base = dict(verify_lane={"enabled": True, "review": True})
    on = _settings(tmp_path, core={"verify_lane": True}, **base)
    off = _settings(tmp_path, core={}, **base)
    assert len(_lane_sweep_spawns(monkeypatch, on)) == 1       # flag on, no live lane: tick spawns
    _live_lane(tmp_path, monkeypatch, "verify")
    assert _lane_sweep_spawns(monkeypatch, on) == []           # flag on + live lane: skipped
    got = _lane_sweep_spawns(monkeypatch, off)                 # flag off: unchanged, even with a live lane
    assert len(got) == 1 and got[0]["review"] is True
    _live_lane(tmp_path, monkeypatch, "verify", alive=False)
    assert len(_lane_sweep_spawns(monkeypatch, on)) == 1       # dead lane: tick spawns again


# --- the `lane` verb --------------------------------------------------------------------


def test_lane_verb_is_registered():
    assert "lane" in cli_registry.VERBS
    assert cli_registry.VERBS["lane"][0] == "lane"


def test_lane_runner_exits_2_without_starting_anything(monkeypatch, capsys):
    from agentflow_loop.cli_commands import lane as cmd
    monkeypatch.setattr(core_lane_steps, "build_host",
                        lambda *a, **k: pytest.fail("built a host"))
    monkeypatch.setattr(cmd, "load_settings", lambda: pytest.fail("loaded settings"))
    assert cmd.dispatch(SimpleNamespace(name="runner", once=False)) == 2
    assert "runner lane not built yet (P2)" in capsys.readouterr().out


def test_lane_janitor_serves_the_built_host(monkeypatch, tmp_path):
    from agentflow_loop.cli_commands import lane as cmd
    served = []
    st = _settings(tmp_path)
    monkeypatch.setattr(cmd, "load_settings", lambda: st)
    host = SimpleNamespace(serve=lambda max_passes=None: served.append(max_passes) or 0)
    monkeypatch.setattr(core_lane_steps, "build_host", lambda name, settings: host)
    assert cmd.dispatch(SimpleNamespace(name="janitor", once=True)) == 0
    assert served == [1]
    assert cmd.dispatch(SimpleNamespace(name="verify", once=False)) == 0
    assert served == [1, None]


def test_build_host_names_the_lane_and_hooks_the_plan(tmp_path):
    host = core_lane_steps.build_host("verify", _settings(tmp_path, verify={"accept_requests": True}))
    assert host.name == "verify" and host.extra is not None
    assert core_lane_steps.build_host("janitor", _settings(tmp_path)).name == "janitor"


# --- `core up` ----------------------------------------------------------------------------


def test_core_up_reads_the_unbuilt_runner_as_not_enabled(tmp_path):
    spawned = []
    seams = SimpleNamespace(verb_registered=lambda v: True,
                            lane_unbuilt=core_lane.UNBUILT.get,
                            spawn_cli=lambda argv: spawned.append(argv) or 9,
                            pid_alive=lambda p, s=None: False,
                            proc_started=lambda p: None)
    line = core_up._ensure_component(_settings(tmp_path, core={"runner": True}),
                                     core_up.RUNNER, seams)
    assert line == "runner: not enabled (runner lane not built yet)"
    assert spawned == []
    janitor_line = core_up._ensure_component(
        _settings(tmp_path, core={"janitor_lane": True}), core_up.LANES[0], seams)
    assert janitor_line == "janitor: started (pid 9)"


def test_real_core_up_seams_carry_the_unbuilt_map(tmp_path):
    seams = core_up.real_seams(_settings(tmp_path))
    assert seams.lane_unbuilt("runner") == "runner lane not built yet"
    assert seams.lane_unbuilt("janitor") is None
