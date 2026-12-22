"""The tick must reach its tail: a stale quality measurement is never a suite run
inside the tick, the heavy-test slot is never waited on by it, long steps beat,
and the cheap tail runs even when the dispatch lane raised.

2026-12-03: backlog_pass -> find_all -> quality.measure ran every stale repo's
whole suite inline (ProtectedApp alone burned its 900 s timeout while
the heavy slot was saturated) with no heartbeat; liveness ended the tick after
1800 s of silence, four times, and propel_pass never ran.

Every seam is faked: no real subprocess, no real lock, no real sleep.
"""

import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import backlog, heavy_test_slot, pulse_steps, quality, tick, tick_watchdog

NOW = datetime(2026, 12, 3, 23, 26, 11)


def _seams(run=(0, "3 passed in 1s"), git=(0, "")):
    calls = {"run": [], "git": []}

    def _run(command, cwd, timeout):
        calls["run"].append(command)
        return run

    def _git(root, *args):
        calls["git"].append(args)
        return git

    return SimpleNamespace(run=_run, git=_git, calls=calls)


def _policy(*repos, suite="fake suite"):
    return backlog.Policy(
        repos=tuple(repos),
        quality={"floor": {"failed": 0, "skipped": 0},
                 "checks": {r: {"suite": suite} for r in repos}})


def _repo(tmp_path, name="R"):
    root = tmp_path / name
    root.mkdir(exist_ok=True)
    return root


def _cache(state_dir, repo, at, code=0, output="1 passed in 1s"):
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "quality.json").write_text(json.dumps(
        {repo: {"suite": {"at": at.isoformat(timespec="seconds"), "code": code,
                          "output": output}}}), encoding="utf-8")


# ---- a stale measurement is never a suite run inside the tick -----------------------------

def test_inline_false_never_runs_a_stale_suite(tmp_path):
    root, sd, sm = _repo(tmp_path), tmp_path / "state", _seams()
    entry = quality.measure(root, "R", "suite", "fake suite", quality.SUITE_MAX_AGE, sd, sm,
                            NOW, inline=False)
    assert entry is None and sm.calls["run"] == [] and sm.calls["git"] == []


def test_inline_false_answers_the_stale_entry_as_it_stands(tmp_path):
    root, sd, sm = _repo(tmp_path), tmp_path / "state", _seams()
    _cache(sd, "R", NOW - timedelta(days=3), code=1, output="2 failed in 1s")
    entry = quality.measure(root, "R", "suite", "fake suite", quality.SUITE_MAX_AGE, sd, sm,
                            NOW, inline=False)
    assert entry["code"] == 1 and sm.calls["run"] == []


def test_inline_true_still_runs_a_stale_suite(tmp_path):
    root, sd, sm = _repo(tmp_path), tmp_path / "state", _seams()
    entry = quality.measure(root, "R", "suite", "fake suite", quality.SUITE_MAX_AGE, sd, sm, NOW)
    assert entry["code"] == 0 and sm.calls["run"] == ["fake suite"]


def test_is_stale_reads_only_the_cache(tmp_path):
    sd = tmp_path / "state"
    assert quality.is_stale("R", "suite", "cmd", quality.SUITE_MAX_AGE, sd, NOW)
    _cache(sd, "R", NOW - timedelta(hours=1))
    assert not quality.is_stale("R", "suite", "cmd", quality.SUITE_MAX_AGE, sd, NOW)
    assert not quality.is_stale("R", "suite", None, quality.SUITE_MAX_AGE, sd, NOW)
    assert not quality.is_stale("R", "suite", "cmd", quality.SUITE_MAX_AGE, None, NOW)


def test_the_finders_do_not_run_a_suite_when_not_inline(tmp_path):
    _repo(tmp_path)
    sm = _seams(run=(1, "3 failed in 1s"))
    found = backlog.find_all(tmp_path, _policy("R"), state_dir=tmp_path / "state", seams=sm,
                             now=NOW, inline=False)
    assert sm.calls["run"] == [] and not any(f.kind == "failing-test" for f in found)


def test_the_finders_still_run_inline_by_default(tmp_path):
    _repo(tmp_path)
    sm = _seams(run=(1, "3 failed in 1s"))
    found = backlog.find_all(tmp_path, _policy("R"), state_dir=tmp_path / "state", seams=sm, now=NOW)
    assert sm.calls["run"] == ["fake suite"] and any(f.kind == "failing-test" for f in found)


# ---- long steps beat, and carry their own bound -------------------------------------------

def test_find_all_beats_per_repo(tmp_path, monkeypatch):
    for name in ("A", "B"):
        _repo(tmp_path, name)
    steps = []
    monkeypatch.setattr(tick_watchdog, "note_step", lambda step, **kw: steps.append(step))
    backlog.find_all(tmp_path, _policy("A", "B"), state_dir=tmp_path / "state",
                     seams=_seams(), now=NOW, inline=False)
    assert "backlog scan A" in steps and "backlog scan B" in steps


def test_find_all_stops_at_its_own_budget_and_says_so(tmp_path, monkeypatch):
    for name in ("A", "B", "C"):
        _repo(tmp_path, name)
    now = {"t": 0.0}

    def spend(root, repo, **kw):                       # repo A's work uses the whole share
        now["t"] = 50.0
        return []
    monkeypatch.setattr(backlog, "FINDERS", (spend,))
    monkeypatch.setattr(backlog, "_PATH_FINDERS", ())
    monkeypatch.setattr(backlog, "_QUALITY_FINDERS", ())
    logs = []
    backlog.find_all(tmp_path, _policy("A", "B", "C"), state_dir=tmp_path / "state",
                     seams=_seams(), now=NOW, inline=False, budget_s=10,
                     clock=lambda: now["t"], log=logs.append)
    assert any("scan budget 10s spent before B" in line for line in logs)


# ---- the detached worker: slot-wrapped, bounded, single-flight ---------------------------

class FakeSlot:
    def __init__(self, deny_after=None):
        self.entered, self.deny_after, self.timeouts = [], deny_after, []

    def __call__(self, verb, **kw):
        outer = self

        class Ctx:
            def __enter__(self_):
                if outer.deny_after is not None and len(outer.entered) >= outer.deny_after:
                    raise heavy_test_slot.HeavySlotTimeout("no slot free after 600s")
                outer.entered.append(verb)
                outer.timeouts.append(kw.get("timeout_s"))

            def __exit__(self_, *exc):
                return False
        return Ctx()


def test_worker_runs_each_stale_suite_inside_the_heavy_slot(tmp_path):
    _repo(tmp_path, "A")
    _repo(tmp_path, "B")
    sm, slot, sd = _seams(), FakeSlot(), tmp_path / "state"
    out = backlog.measure_quality(tmp_path, _policy("A", "B"), sd, seams=sm, slot=slot,
                                  slot_timeout_s=123, now_fn=lambda: NOW)
    assert slot.entered == ["quality suite A", "quality suite B"]
    assert slot.timeouts == [123, 123]
    assert out["measured"] == ["A/suite", "B/suite"] and sm.calls["run"] == ["fake suite"] * 2
    assert json.loads((sd / "quality.json").read_text())["A"]["suite"]["code"] == 0


def test_worker_skips_fresh_entries(tmp_path):
    _repo(tmp_path)
    sd = tmp_path / "state"
    _cache(sd, "R", NOW - timedelta(hours=1))
    sm, slot = _seams(), FakeSlot()
    out = backlog.measure_quality(tmp_path, _policy("R"), sd, seams=sm, slot=slot,
                                  now_fn=lambda: NOW)
    assert out == {"measured": [], "skipped": [], "deferred": []} and sm.calls["run"] == []


def test_worker_stops_and_names_what_it_left_when_the_slot_wait_runs_out(tmp_path):
    for name in ("A", "B", "C"):
        _repo(tmp_path, name)
    sm, slot, logs = _seams(), FakeSlot(deny_after=1), []
    out = backlog.measure_quality(tmp_path, _policy("A", "B", "C"), tmp_path / "state",
                                  seams=sm, slot=slot, log=logs.append, now_fn=lambda: NOW)
    assert out["measured"] == ["A/suite"] and out["deferred"] == ["B/suite", "C/suite"]
    assert sm.calls["run"] == ["fake suite"]            # B never ran beside a saturated slot
    assert any("no heavy-test slot for B suite" in line for line in logs)


def test_worker_survives_one_broken_measurement(tmp_path):
    _repo(tmp_path, "A")
    _repo(tmp_path, "B")
    calls = []

    def run(command, cwd, timeout):
        calls.append(cwd.name)
        if cwd.name == "A":
            raise OSError("boom")
        return 0, "1 passed in 1s"

    sm = SimpleNamespace(run=run, git=lambda root, *a: (0, ""))
    out = backlog.measure_quality(tmp_path, _policy("A", "B"), tmp_path / "state", seams=sm,
                                  slot=FakeSlot(), now_fn=lambda: NOW)
    assert out["skipped"] == ["A/suite"] and out["measured"] == ["B/suite"]


def test_spawn_worker_starts_one_detached_backlog_measure(tmp_path):
    spawned = []
    s = SimpleNamespace(state_dir=tmp_path)
    assert quality.spawn_worker(s, spawn_fn=spawned.append, probe=lambda: True,
                                free_ram=lambda: 64.0)
    assert spawned == [("backlog", "measure")]


def test_spawn_worker_is_single_flight(tmp_path):
    spawned = []
    s = SimpleNamespace(state_dir=tmp_path)
    assert not quality.spawn_worker(s, spawn_fn=spawned.append, probe=lambda: False,
                                    free_ram=lambda: 64.0)
    assert spawned == []


def test_spawn_worker_holds_back_under_the_ram_floor(tmp_path):
    spawned, logs = [], []
    s = SimpleNamespace(state_dir=tmp_path)
    assert not quality.spawn_worker(s, spawn_fn=spawned.append, probe=lambda: True,
                                    free_ram=lambda: 0.1, log=logs.append)
    assert spawned == [] and any("RAM floor" in line for line in logs)


def test_spawn_worker_never_raises(tmp_path):
    def boom(args):
        raise OSError("no launcher")
    s = SimpleNamespace(state_dir=tmp_path)
    assert not quality.spawn_worker(s, spawn_fn=boom, probe=lambda: True, free_ram=lambda: 64.0)


# ---- the tick's backlog step hands the work off instead of doing it -----------------------

def _step_settings(tmp_path, repos=("R",)):
    sd = tmp_path / "state"
    sd.mkdir(parents=True, exist_ok=True)
    (tmp_path / "ws" / "R").mkdir(parents=True, exist_ok=True)
    policy = tmp_path / "backlog_policy.yaml"
    policy.write_text("repos: [R]\nauthorised: []\nquality:\n  checks:\n    R:\n"
                      "      suite: fake suite\n", encoding="utf-8")
    return SimpleNamespace(workspace=tmp_path / "ws", protected=set(), backlog_policy=policy,
                           backlog_state=sd / "backlog.json", state_dir=sd,
                           log_file=sd / "agentflow.log")


def _deps():
    return SimpleNamespace(directives=lambda: [], approve=lambda r, f: {},
                           service=SimpleNamespace(set_status=lambda *a, **k: {}))


def test_backlog_pass_spawns_the_worker_and_generates_without_a_suite(tmp_path, monkeypatch):
    from agentflow_loop.pulse_steps import backlog as step
    s, seen, spawned = _step_settings(tmp_path), {}, []
    monkeypatch.setattr(quality, "spawn_worker", lambda settings, **kw: spawned.append(1) or True)
    monkeypatch.setattr(backlog, "generate",
                        lambda ws, policy, st, now, **kw: seen.update(kw) or {})
    step.backlog_pass(s, _deps(), NOW, {"blocked": []})
    assert spawned == [1]
    assert seen["inline"] is False and seen["scan_budget_s"] == step.BACKLOG_SCAN_BUDGET_S


def test_backlog_pass_spawns_nothing_when_every_measurement_is_fresh(tmp_path, monkeypatch):
    from agentflow_loop.pulse_steps import backlog as step
    s, spawned = _step_settings(tmp_path), []
    _cache(s.state_dir, "R", datetime.now())
    monkeypatch.setattr(quality, "spawn_worker", lambda settings, **kw: spawned.append(1) or True)
    monkeypatch.setattr(backlog, "generate", lambda *a, **kw: {})
    step.backlog_pass(s, _deps(), datetime.now(), {"blocked": []})
    assert spawned == []


def test_a_failed_spawn_never_stops_the_backlog_pass(tmp_path, monkeypatch):
    from agentflow_loop.pulse_steps import backlog as step
    s, seen = _step_settings(tmp_path), {}

    def boom(settings, **kw):
        raise RuntimeError("spawn exploded")
    monkeypatch.setattr(quality, "spawn_worker", boom)
    monkeypatch.setattr(backlog, "generate", lambda *a, **kw: seen.setdefault("ran", True) and {})
    step.backlog_pass(s, _deps(), NOW, {"blocked": []})
    assert seen["ran"]


def test_backlog_pass_beats_before_each_long_part(tmp_path, monkeypatch):
    from agentflow_loop.pulse_steps import backlog as step
    s, steps = _step_settings(tmp_path), []
    monkeypatch.setattr(tick_watchdog, "note_step", lambda name, **kw: steps.append(name))
    monkeypatch.setattr(quality, "spawn_worker", lambda settings, **kw: False)
    monkeypatch.setattr(backlog, "generate", lambda *a, **kw: {})
    step.backlog_pass(s, _deps(), NOW, {"blocked": []})
    assert steps[:2] == ["backlog: quality measurements", "backlog: generate"]


# ---- the tail runs even when the dispatch lane raised ------------------------------------

def _tick_settings(tmp_path):
    from agentflow_loop.config import Limits
    sd = tmp_path / "state"
    return SimpleNamespace(
        name="t", workspace=tmp_path / "ws", state_dir=sd, protected=frozenset(),
        limits=Limits(max_concurrent_agents=1, max_wakes_per_day=2, min_free_ram_gb=4),
        memory_triage=False, approvers=("robert",), inbox=sd / "inbox",
        processing=sd / "processing", done=sd / "done", outbox=sd / "outbox",
        state_file=sd / "state.json", lock_file=sd / "tick.lock", log_file=sd / "agentflow.log",
        reviews=sd / "reviews", digest=sd / "digest.md", backlog_policy=sd / "backlog_policy.yaml",
        backlog_state=sd / "backlog.json", decisions_file=sd / "decisions.json",
        decisions_sent=sd / "decisions.sent", alive_file=sd / "resident.alive",
        claude_cli="claude", dispatch_logs=sd / "dispatch_logs")


def _run_tick(tmp_path, monkeypatch, **patches):
    from agentflow_loop.accounts import AccountCheck
    s = _tick_settings(tmp_path)
    ran = []
    deps = SimpleNamespace(directives=lambda: [], last_runs=lambda: {},
                           pid_alive=lambda pid, st=None: False, head=lambda *a: "x",
                           run_headless=lambda t: ({}, ""), set_status=lambda *a, **k: {},
                           redispatch=lambda *a: {}, approve=lambda *a: {},
                           diagnose_run=lambda *a: None)
    for name in ("rebalance_pass", "drain_inbox", "decisions_pass", "board_pass",
                 "daily_housekeeping", "propel_pass", "subtask_pass", "decompose_pass",
                 "order_supersede_pass", "refill_pass"):
        default = {"drain_inbox": (0, 0, True), "subtask_pass": {"approved": []},
                   "decompose_pass": {"applied": []},
                   "order_supersede_pass": {"superseded": []},
                   "refill_pass": {}}.get(name)
        # Through the registry, not the tick module: monkeypatch.setattr on a name
        # tick only resolves via __getattr__ puts the ORIGINAL function into tick's
        # globals on undo, bypassing every later test's registry spy on that worker.
        monkeypatch.setitem(pulse_steps.REGISTRY, name, patches.pop(name, None) or
                            (lambda *a, _n=name, _d=default, **k: ran.append(_n) or _d))
    for name, fn in patches.items():
        monkeypatch.setitem(pulse_steps.REGISTRY, name, fn)
    ok = lambda st, **k: [AccountCheck(True, "claude", ""), AccountCheck(True, "devin", "")]
    out = tick.run(s, NOW, deps=deps, notifier=SimpleNamespace(notify=lambda *a, **k: "sent"),
                   check_accounts=ok, check_ram=lambda st: (True, ""))
    return s, out, ran


def test_the_tail_runs_after_a_dispatch_lane_failure(tmp_path, monkeypatch):
    def lane(*a, **k):
        raise RuntimeError("lane blew up")
    s, out, ran = _run_tick(tmp_path, monkeypatch, dispatch_lane=lane)
    for name in ("rebalance_pass", "drain_inbox", "decisions_pass", "board_pass",
                 "daily_housekeeping", "propel_pass"):
        assert name in ran
    assert "lane blew up" in out["error"]
    assert "dispatch lane failed: lane blew up" in s.log_file.read_text(encoding="utf-8")


def test_the_tail_runs_after_a_board_or_housekeeping_failure(tmp_path, monkeypatch):
    def broken(*a, **k):
        raise RuntimeError("board down")
    s, out, ran = _run_tick(tmp_path, monkeypatch, board_pass=broken,
                            dispatch_lane=lambda *a, **k: {"written": 0, "running": 0,
                                                           "error": None, "clean": True})
    assert "daily_housekeeping" in ran and "propel_pass" in ran
    assert "board_pass failed: board down" in s.log_file.read_text(encoding="utf-8")
    assert "written" in out                        # the tick still summarised itself


def test_a_failing_rebalance_pass_does_not_abandon_the_tick(tmp_path, monkeypatch):
    def broken(*a, **k):
        raise RuntimeError("rebalancer down")
    s, out, ran = _run_tick(tmp_path, monkeypatch, rebalance_pass=broken,
                            dispatch_lane=lambda *a, **k: {"written": 0, "running": 0,
                                                           "error": None, "clean": True})
    assert "propel_pass" in ran
    assert "rebalance pass failed: rebalancer down" in s.log_file.read_text(encoding="utf-8")


# ---- follow-ups: a failed lane keeps the tail conservative ------------------------------

def _ok_lane(*a, **k):
    return {"written": 0, "running": 0, "error": None, "clean": True}


def test_propel_runs_with_dispatch_off_after_a_failed_lane(tmp_path, monkeypatch):
    from agentflow_loop import hardware_alerts
    monkeypatch.setattr(hardware_alerts, "agent_cap", lambda settings, now: 1)
    seen = {}

    def lane(*a, **k):
        raise RuntimeError("lane blew up")
    _run_tick(tmp_path, monkeypatch, dispatch_lane=lane,
              propel_pass=lambda settings, deps, now, notify, ok: seen.setdefault("ok", ok))
    assert seen["ok"] is False


def test_propel_keeps_dispatch_on_after_a_healthy_lane(tmp_path, monkeypatch):
    from agentflow_loop import hardware_alerts
    monkeypatch.setattr(hardware_alerts, "agent_cap", lambda settings, now: 1)
    seen = {}
    _run_tick(tmp_path, monkeypatch, dispatch_lane=_ok_lane,
              propel_pass=lambda settings, deps, now, notify, ok: seen.setdefault("ok", ok))
    assert seen["ok"] is True


def test_subtask_pass_does_not_fail_open_after_a_failed_lane(tmp_path, monkeypatch):
    from agentflow_loop import hardware_alerts
    monkeypatch.setattr(hardware_alerts, "agent_cap", lambda settings, now: 1)

    def lane(*a, **k):
        raise RuntimeError("lane blew up")
    _s, _out, ran = _run_tick(tmp_path, monkeypatch, dispatch_lane=lane)
    assert "subtask_pass" not in ran
    _s, _out, ran = _run_tick(tmp_path / "ok", monkeypatch, dispatch_lane=_ok_lane)
    assert "subtask_pass" in ran


# ---- follow-ups: quality.json is written atomically -------------------------------------

def test_quality_save_replaces_atomically_and_leaves_no_temp(tmp_path):
    sd = tmp_path / "state"
    quality._save(sd, {"R": {"suite": {"at": "x"}}})
    quality._save(sd, {"R": {"suite": {"at": "y"}}})
    assert json.loads((sd / "quality.json").read_text())["R"]["suite"]["at"] == "y"
    assert [p.name for p in sd.iterdir()] == ["quality.json"]


def test_a_failed_quality_save_keeps_the_old_file_whole(tmp_path, monkeypatch):
    sd = tmp_path / "state"
    quality._save(sd, {"R": {"suite": {"at": "old"}}})

    def boom(src, dst):
        raise OSError("disk full")
    monkeypatch.setattr(quality.os, "replace", boom)
    with pytest.raises(OSError):
        quality._save(sd, {"R": {"suite": {"at": "new"}}})
    assert json.loads((sd / "quality.json").read_text())["R"]["suite"]["at"] == "old"
    assert [p.name for p in sd.iterdir()] == ["quality.json"]      # no stray temp


# ---- follow-ups: visibility and the dirty-checkout backoff ------------------------------

def test_a_dirty_checkout_is_noted_and_not_retried_inside_the_backoff(tmp_path):
    root, sd = _repo(tmp_path), tmp_path / "state"
    dirty = _seams(git=(0, " M x.py\n"))
    assert quality.measure(root, "R", "suite", "cmd", quality.SUITE_MAX_AGE, sd, dirty, NOW) is None
    assert quality.skip_recent(sd, "R", "suite", NOW + timedelta(hours=1)) == quality.SKIP_REASON
    assert backlog.stale_quality_jobs(tmp_path, _policy("R"), sd, NOW + timedelta(hours=1)) == []
    later = NOW + quality.SKIP_BACKOFF + timedelta(minutes=1)
    assert quality.skip_recent(sd, "R", "suite", later) is None
    assert len(backlog.stale_quality_jobs(tmp_path, _policy("R"), sd, later)) == 1


def test_a_good_measurement_clears_the_skip_note(tmp_path):
    root, sd = _repo(tmp_path), tmp_path / "state"
    quality.measure(root, "R", "suite", "cmd", quality.SUITE_MAX_AGE, sd,
                    _seams(git=(0, " M x\n")), NOW)
    later = NOW + quality.SKIP_BACKOFF + timedelta(minutes=1)
    quality.measure(root, "R", "suite", "cmd", quality.SUITE_MAX_AGE, sd, _seams(), later)
    assert quality.skip_recent(sd, "R", "suite", later) is None


def test_backoff_stops_the_per_tick_respawn(tmp_path, monkeypatch):
    from agentflow_loop.pulse_steps import backlog as step
    s, spawned = _step_settings(tmp_path), []
    quality.measure(tmp_path / "ws" / "R", "R", "suite", "cmd", quality.SUITE_MAX_AGE,
                    s.state_dir, _seams(git=(0, " M x\n")), datetime.now())
    monkeypatch.setattr(quality, "spawn_worker", lambda settings, **kw: spawned.append(1) or True)
    monkeypatch.setattr(backlog, "generate", lambda *a, **kw: {})
    step.backlog_pass(s, _deps(), datetime.now(), {"blocked": []})
    assert spawned == []


def test_status_names_stale_age_and_never_measured_with_reason(tmp_path):
    _repo(tmp_path, "A")
    _repo(tmp_path, "B")
    sd = tmp_path / "state"
    _cache(sd, "A", NOW - timedelta(hours=26))
    quality.measure(tmp_path / "B", "B", "suite", "cmd", quality.SUITE_MAX_AGE, sd,
                    _seams(git=(0, " M x\n")), NOW)
    status = backlog.quality_status(tmp_path, _policy("A", "B"), sd, NOW)
    line = quality.format_status(status)
    assert "1 stale (oldest 26h)" in line
    assert f"1 never measured (B: {quality.SKIP_REASON})" in line
    assert "1 backed off" in line


def test_status_is_silent_when_everything_is_fresh(tmp_path):
    _repo(tmp_path)
    sd = tmp_path / "state"
    _cache(sd, "R", NOW - timedelta(hours=1))
    assert quality.format_status(backlog.quality_status(tmp_path, _policy("R"), sd, NOW)) is None


def test_the_tick_logs_the_quality_line_when_non_zero(tmp_path, monkeypatch):
    from agentflow_loop.pulse_steps import backlog as step
    s = _step_settings(tmp_path)
    monkeypatch.setattr(quality, "spawn_worker", lambda settings, **kw: False)
    monkeypatch.setattr(backlog, "generate", lambda *a, **kw: {})
    step.backlog_pass(s, _deps(), NOW, {"blocked": []})
    assert "quality cache: 1 never measured" in s.log_file.read_text(encoding="utf-8")


def test_doctor_row_reports_the_cache_and_fails_only_when_a_week_stale(tmp_path):
    from agentflow_loop import doctor
    s = _step_settings(tmp_path)
    now = datetime.now()
    rows = doctor.quality_cache_checks(s, now)
    assert rows and rows[0][0] is True and "1 never measured" in rows[0][1]
    _cache(s.state_dir, "R", now - timedelta(days=9))
    ok, text = doctor.quality_cache_checks(s, now)[0]
    assert ok is False and "1 stale (oldest 216h)" in text
    _cache(s.state_dir, "R", now)
    assert doctor.quality_cache_checks(s, now) == []
