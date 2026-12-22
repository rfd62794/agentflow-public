"""Every tick step has a bound and a beat: the reaper judges a launcher chain by its
innermost beating process, the backlog scan prunes skip dirs and stops at its
budget, and daily housekeeping yields (never blocks propulsion).

2026-12-04: "ended hung agentflow tick ... (quiet 1875s)" was the age of the
launcher wrappers (run-hidden.pyw -> venv python -> the tick), not silence: the
tick below them had beaten two minutes earlier and died with them at 30 min of
wall age. find_untested_modules also spent 5+ minutes in one repo.

Every seam is faked: no real process, no real sleep.
"""

import json
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import audit, backlog, levels, pulse_steps, review_clone, tick_watchdog, \
    trajectory

NOW = datetime(2026, 12, 4, 1, 27, 27)


class FakeClock:
    """Moves only when told (or `step` per read); never raises on extra reads."""

    def __init__(self, step=0.0):
        self.now, self.step = 0.0, step

    def __call__(self):
        self.now += self.step
        return self.now


# ---- the reaper judges the launcher chain by its beating descendant -----------------------

def _settings(tmp_path):
    sd = tmp_path / "state"
    sd.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(state_dir=sd,
                           pulse=SimpleNamespace(max_tick_age_s=1800, tick_hard_budget_s=0,
                                                 max_tick_total_s=0),
                           log_file=sd / "agentflow.log", name="t")


def _beat(settings, pid, beat_at):
    (settings.state_dir / "tick.heartbeat.json").write_text(json.dumps(
        {"pid": pid, "step": "daily_housekeeping", "step_started": beat_at,
         "beat_at": beat_at}), encoding="utf-8")


def _reap(settings, procs):
    ended = []
    seams = SimpleNamespace(loop_procs=lambda: procs,
                            terminate_proc=lambda pid: ended.append(pid) or True)
    levels._reap_hung(settings, NOW, seams)
    return ended


def _chain(started):
    # run-hidden.pyw -> venv python -> the interpreter that runs the tick
    return [{"pid": 9664, "ppid": 1, "verb": "tick", "started": started},
            {"pid": 22196, "ppid": 9664, "verb": "tick", "started": started},
            {"pid": 56504, "ppid": 22196, "verb": "tick", "started": started},
            {"pid": 37360, "ppid": 56504, "verb": "tick", "started": started}]


def test_a_beating_tick_is_not_ended_for_its_wrappers_age(tmp_path):
    st = _settings(tmp_path)
    started = NOW.timestamp() - 1875
    _beat(st, 37360, NOW.timestamp() - 140)                    # beat two minutes ago
    assert _reap(st, _chain(started)) == []


def test_a_silent_chain_is_still_ended_whole(tmp_path):
    st = _settings(tmp_path)
    started = NOW.timestamp() - 1875
    _beat(st, 37360, NOW.timestamp() - 1850)                   # nothing for 30 min
    assert sorted(_reap(st, _chain(started))) == [9664, 22196, 37360, 56504]


def test_a_beat_from_an_unrelated_process_does_not_save_a_wrapper(tmp_path):
    st = _settings(tmp_path)
    started = NOW.timestamp() - 1875
    _beat(st, 4242, NOW.timestamp() - 10)                      # someone else's tick
    chain = [{"pid": 9664, "ppid": 1, "verb": "tick", "started": started}]
    assert _reap(st, chain) == [9664]


def test_launchers_alive_with_a_dead_worker_and_an_old_heartbeat_are_ended(tmp_path):
    """The worker died but its wrappers linger: the stale heartbeat belongs to a pid
    that is not in their family, so they are judged from their start and ended at
    max_tick_age_s."""
    st = _settings(tmp_path)
    started = NOW.timestamp() - 1875
    _beat(st, 37360, NOW.timestamp() - 1700)                    # dead worker's last beat
    wrappers = [p for p in _chain(started) if p["pid"] != 37360]
    assert sorted(_reap(st, wrappers)) == [9664, 22196, 56504]


def test_a_tick_that_beats_forever_is_ended_at_the_absolute_cap(tmp_path):
    st = _settings(tmp_path)
    st.pulse.tick_hard_budget_s = 2400                          # cap = 3 x = 7200 s
    started = NOW.timestamp() - 7300
    _beat(st, 37360, NOW.timestamp() - 5)                       # beating right now
    ended = _reap(st, _chain(started))
    assert sorted(ended) == [9664, 22196, 37360, 56504]
    log = (st.state_dir / "agentflow.log").read_text(encoding="utf-8")
    assert "ended over-age agentflow tick pid 37360 (age 7300s > cap 7200s)" in log
    assert "hung" not in log


def test_a_beating_tick_under_the_cap_is_left_alone(tmp_path):
    st = _settings(tmp_path)
    st.pulse.tick_hard_budget_s = 2400
    _beat(st, 37360, NOW.timestamp() - 5)
    assert _reap(st, _chain(NOW.timestamp() - 7000)) == []


def test_the_cap_is_configurable_and_zero_budget_turns_it_off(tmp_path):
    st = _settings(tmp_path)
    st.pulse.tick_hard_budget_s = 2400
    st.pulse.max_tick_total_s = 4000
    assert levels._max_tick_total_s(st) == 4000
    st.pulse.max_tick_total_s = 0
    assert levels._max_tick_total_s(st) == 7200
    st.pulse.tick_hard_budget_s = 0
    assert levels._max_tick_total_s(st) == 0
    _beat(st, 37360, NOW.timestamp() - 5)
    assert _reap(st, _chain(NOW.timestamp() - 90000)) == []     # cap off, beating: left alone


def test_pulse_processes_are_not_subject_to_the_tick_cap(tmp_path):
    st = _settings(tmp_path)
    st.pulse.tick_hard_budget_s = 2400
    _beat(st, 5, NOW.timestamp() - 5)
    procs = [{"pid": 5, "ppid": 1, "verb": "pulse", "started": NOW.timestamp() - 9000}]
    assert _reap(st, procs) == []


def test_a_chain_with_no_ppid_data_falls_back_to_the_old_judgement(tmp_path):
    st = _settings(tmp_path)
    started = NOW.timestamp() - 1875
    _beat(st, 37360, NOW.timestamp() - 10)
    procs = [{"pid": 9664, "verb": "tick", "started": started},
             {"pid": 37360, "verb": "tick", "started": started}]
    assert _reap(st, procs) == [9664]                          # no ppid: wrapper judged alone


def test_family_collects_descendants_only(tmp_path):
    procs = _chain(1.0) + [{"pid": 7, "ppid": 1, "verb": "pulse", "started": 1.0}]
    assert levels._family(procs[1], procs) == {22196, 56504, 37360}
    assert levels._family({"pid": 7}, procs) == {7}


def test_loop_procs_carries_the_parent_pid(monkeypatch):
    from agentflow_loop import doctor
    monkeypatch.setattr(doctor, "running_python_processes", lambda: [
        ("C:/x/pythonw.exe", "pythonw -m agentflow_loop.cli tick", 11, 5),
        ("C:/x/pythonw.exe", "pythonw -m agentflow_loop.cli tick", 12, 11)])
    monkeypatch.setattr(levels, "_proc_started", lambda pid: 100.0)
    assert [(p["pid"], p["ppid"]) for p in levels._loop_procs()] == [(11, 5), (12, 11)]


# ---- the backlog scan prunes, beats and stops at its budget -------------------------------

def _tree(tmp_path):
    root = tmp_path / "R"
    (root / "src").mkdir(parents=True)
    (root / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    for skip in ("node_modules", ".git", ".venv", ".worktrees"):
        deep = root / skip / "pkg" / "deep"
        deep.mkdir(parents=True)
        (deep / "ignored.py").write_text("x = 1\n", encoding="utf-8")
    return root


def test_walk_prunes_skip_dirs_without_descending(tmp_path, monkeypatch):
    root = _tree(tmp_path)
    visited = []
    real = os.walk

    def spy(top, *a, **k):
        for dirpath, dirnames, filenames in real(top, *a, **k):
            visited.append(Path(dirpath))
            yield dirpath, dirnames, filenames
    monkeypatch.setattr(backlog.os, "walk", spy)
    found = [p.name for p in backlog._walk(root, (".py",))]
    assert found == ["a.py"]
    assert not any(part in backlog.SKIP_DIRS
                   for d in visited for part in d.relative_to(root).parts)


def test_walk_beats_every_n_files(tmp_path, monkeypatch):
    root = tmp_path / "R"
    root.mkdir()
    for i in range(10):
        (root / f"f{i}.py").write_text("x\n", encoding="utf-8")
    monkeypatch.setattr(backlog, "SCAN_CHECK_EVERY", 3)
    beats = []
    monkeypatch.setattr(tick_watchdog, "note_step", lambda step, **kw: beats.append(step))
    assert len(list(backlog._walk(root, (".py",)))) == 10
    assert beats == ["backlog scan"] * 3


def _two_finders(monkeypatch, tmp_path, slow_repo_cost):
    for name in ("Slow", "Fast"):
        (tmp_path / name).mkdir(exist_ok=True)
    clock, ran = FakeClock(), []

    def slow(root, repo, **kw):
        ran.append(f"slow:{repo}")
        if repo == "Slow":
            clock.now += slow_repo_cost
            backlog._scan_check()                     # what _walk does every N files
        return []

    def second(root, repo, **kw):
        ran.append(f"second:{repo}")
        backlog._scan_check()
        return [backlog.Finding("missing-readme", repo, "readme", "x", ("README.md",))]
    monkeypatch.setattr(backlog, "FINDERS", (slow, second))
    monkeypatch.setattr(backlog, "_PATH_FINDERS", ())
    monkeypatch.setattr(backlog, "_QUALITY_FINDERS", ())
    return clock, ran


def test_a_finder_over_its_own_budget_is_cut_and_the_repos_later_finders_still_run(
        tmp_path, monkeypatch):
    clock, ran = _two_finders(monkeypatch, tmp_path, backlog.FINDER_SCAN_BUDGET_S + 1)
    logs = []
    found = backlog.find_all(tmp_path, backlog.Policy(repos=("Slow", "Fast")),
                             clock=clock, log=logs.append, inline=False)
    assert ran == ["slow:Slow", "second:Slow", "slow:Fast", "second:Fast"]
    assert sorted(f.repo for f in found) == ["Fast", "Slow"]      # Slow keeps its second finder's finding
    assert any("slow in Slow hit its scan budget" in line for line in logs)
    assert getattr(backlog._scan, "deadline", None) is None      # never leaks past find_all


def test_the_repo_budget_still_caps_the_sum_of_its_finders(tmp_path, monkeypatch):
    clock, ran = _two_finders(monkeypatch, tmp_path, backlog.REPO_SCAN_BUDGET_S + 1)
    logs = []
    found = backlog.find_all(tmp_path, backlog.Policy(repos=("Slow", "Fast")),
                             clock=clock, log=logs.append, inline=False)
    assert [f.repo for f in found] == ["Fast"]                   # Slow's second finder had no time
    assert sum("hit its scan budget" in line for line in logs) == 2


def test_the_walk_order_is_stable_and_sorted(tmp_path):
    root = tmp_path / "R"
    for d in ("b", "a"):
        (root / d).mkdir(parents=True)
        for f in ("z.py", "m.py"):
            (root / d / f).write_text("x\n", encoding="utf-8")
    names = [p.relative_to(root).as_posix() for p in backlog._walk(root, (".py",))]
    assert names == ["a/m.py", "a/z.py", "b/m.py", "b/z.py"]


def test_the_untested_module_scan_still_finds_the_gap(tmp_path):
    root = tmp_path / "R"
    (root / "src").mkdir(parents=True)
    (root / "tests").mkdir()
    body = "\n".join(f"x{i} = {i}" for i in range(45)) + "\n"
    for name in ("covered", "missed"):
        (root / "src" / f"{name}.py").write_text(body, encoding="utf-8")
    (root / "tests" / "test_covered.py").write_text("import covered\n", encoding="utf-8")
    found = backlog.find_untested_modules(root, "R", children=())
    assert [f.path_hint if hasattr(f, "path_hint") else f.title for f in found] \
        and any("missed.py" in f.title for f in found) \
        and not any("covered.py" in f.title and "missed" not in f.title for f in found)


# ---- daily housekeeping yields and never blocks propulsion -------------------------------

def _hk_settings(tmp_path):
    sd = tmp_path / "state"
    sd.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(state_dir=sd, log_file=sd / "agentflow.log", workspace=tmp_path)


def _log_text(st):
    return st.log_file.read_text(encoding="utf-8") if st.log_file.exists() else ""


def test_a_deferred_trajectory_harvest_is_not_marked_done_and_says_why(tmp_path, monkeypatch):
    st, marked = _hk_settings(tmp_path), []
    monkeypatch.setattr(trajectory, "due", lambda s, n: True)
    monkeypatch.setattr(trajectory, "run", lambda s, now=None, **kw: {
        "last_run": {"written": 1, "deferred": True}})
    monkeypatch.setattr(trajectory, "mark_done", lambda s, n: marked.append(1))
    monkeypatch.setattr(audit, "due", lambda s, n: False)
    monkeypatch.setattr(review_clone, "due", lambda s, n: False)
    pulse_steps.daily_housekeeping(st, SimpleNamespace(), NOW, None, True)
    assert marked == []
    assert "trajectory harvest deferred" in _log_text(st)


def test_a_finished_trajectory_harvest_is_marked_done(tmp_path, monkeypatch):
    st, marked = _hk_settings(tmp_path), []
    monkeypatch.setattr(trajectory, "due", lambda s, n: True)
    monkeypatch.setattr(trajectory, "run", lambda s, now=None, **kw: {
        "last_run": {"written": 1, "deferred": False}})
    monkeypatch.setattr(trajectory, "mark_done", lambda s, n: marked.append(1))
    monkeypatch.setattr(audit, "due", lambda s, n: False)
    monkeypatch.setattr(review_clone, "due", lambda s, n: False)
    pulse_steps.daily_housekeeping(st, SimpleNamespace(), NOW, None, True)
    assert marked == [1]


def test_a_spent_budget_skips_the_remaining_passes_without_marking_them(tmp_path, monkeypatch):
    st, calls = _hk_settings(tmp_path), []
    clock = FakeClock()
    monkeypatch.setattr(trajectory, "due", lambda s, n: True)

    def harvest(s, now=None, deadline=None, clock=None):
        calls.append("trajectory")
        return {"last_run": {"deferred": False}}
    monkeypatch.setattr(trajectory, "run", harvest)
    monkeypatch.setattr(trajectory, "mark_done", lambda s, n: None)
    monkeypatch.setattr(audit, "due", lambda s, n: True)
    monkeypatch.setattr(audit, "run", lambda *a, **k: calls.append("audit") or {})
    monkeypatch.setattr(audit, "mark_done", lambda s, n: calls.append("audit-done"))
    monkeypatch.setattr(review_clone, "due", lambda s, n: True)
    monkeypatch.setattr(review_clone, "gc", lambda *a, **k: calls.append("gc") or {})
    monkeypatch.setattr(review_clone, "mark_done", lambda s, n: calls.append("gc-done"))

    def spend_budget(*a, **k):
        clock.now += 1000                              # the harvest used the whole share
        return {"last_run": {"deferred": False}}
    monkeypatch.setattr(trajectory, "run", spend_budget)
    pulse_steps.daily_housekeeping(st, SimpleNamespace(), NOW, None, True,
                                   budget_s=600, clock=clock)
    assert calls == []                                 # audit and gc left for the next tick


def test_a_deferred_audit_keeps_its_marker_open(tmp_path, monkeypatch):
    st, marked = _hk_settings(tmp_path), []
    monkeypatch.setattr(trajectory, "due", lambda s, n: False)
    monkeypatch.setattr(audit, "due", lambda s, n: True)
    monkeypatch.setattr(audit, "run", lambda *a, **k: {"deferred": ["RepoB"]})
    monkeypatch.setattr(audit, "mark_done", lambda s, n: marked.append(1))
    monkeypatch.setattr(review_clone, "due", lambda s, n: False)
    pulse_steps.daily_housekeeping(st, SimpleNamespace(), NOW, None, True)
    assert marked == [] and "audit deferred" in _log_text(st) and "RepoB" in _log_text(st)


def test_a_deferred_gc_keeps_its_marker_open(tmp_path, monkeypatch):
    st, marked = _hk_settings(tmp_path), []
    monkeypatch.setattr(trajectory, "due", lambda s, n: False)
    monkeypatch.setattr(audit, "due", lambda s, n: False)
    monkeypatch.setattr(review_clone, "due", lambda s, n: True)
    monkeypatch.setattr(review_clone, "gc", lambda *a, **k: {
        "removed": [], "skipped": [], "deferred": True})
    monkeypatch.setattr(review_clone, "mark_done", lambda s, n: marked.append(1))
    pulse_steps.daily_housekeeping(st, SimpleNamespace(), NOW, None, True)
    assert marked == [] and "review-clone gc deferred" in _log_text(st)


def test_housekeeping_beats_before_each_pass(tmp_path, monkeypatch):
    st, beats = _hk_settings(tmp_path), []
    monkeypatch.setattr(tick_watchdog, "note_step", lambda step, **kw: beats.append(step))
    monkeypatch.setattr(trajectory, "due", lambda s, n: True)
    monkeypatch.setattr(trajectory, "run", lambda *a, **k: {"last_run": {}})
    monkeypatch.setattr(trajectory, "mark_done", lambda s, n: None)
    monkeypatch.setattr(audit, "due", lambda s, n: True)
    monkeypatch.setattr(audit, "run", lambda *a, **k: {})
    monkeypatch.setattr(audit, "mark_done", lambda s, n: None)
    monkeypatch.setattr(review_clone, "due", lambda s, n: True)
    monkeypatch.setattr(review_clone, "gc", lambda *a, **k: {"removed": [], "skipped": []})
    monkeypatch.setattr(review_clone, "mark_done", lambda s, n: None)
    pulse_steps.daily_housekeeping(st, SimpleNamespace(), NOW, None, True)
    assert beats == ["housekeeping: trajectory harvest", "housekeeping: audit",
                     "housekeeping: review-clone gc"]


# ---- the passes' own loops check the deadline ---------------------------------------------

def test_review_clone_gc_stops_between_clones_at_the_deadline(tmp_path):
    st = SimpleNamespace(state_dir=tmp_path / "state")
    root = st.state_dir / "review-clones"
    for n in range(3):
        (root / f"repo-aaaa1111222{n}-20260101_000000").mkdir(parents=True)
    clock = FakeClock()
    seen = {"n": 0}

    def ticking():
        seen["n"] += 1
        return 0.0 if seen["n"] <= 1 else 100.0           # budget gone after one clone
    out = review_clone.gc(st, now=datetime(2026, 12, 4), deadline=10.0, clock=ticking)
    assert out["deferred"] is True and len(out["removed"]) == 1
    again = review_clone.gc(st, now=datetime(2026, 12, 4))
    assert len(again["removed"]) == 2 and "deferred" not in again


def test_audit_skips_repos_after_the_deadline_and_leaves_them_unstamped(tmp_path):
    sd = tmp_path / "state"
    board_file = tmp_path / "projects.yaml"
    board_file.write_text("projects:\n  - {name: A, tier: active, repo: me/A}\n"
                          "  - {name: B, tier: active, repo: me/B}\n", encoding="utf-8")
    st = SimpleNamespace(
        workspace=tmp_path / "ws", state_dir=sd, log_file=sd / "agentflow.log",
        board_file=board_file, protected=frozenset(),
        notifier="agentflow_loop.notify:FileNotifier",
        audit=SimpleNamespace(enabled=True, daily_at="00:00", repos_per_day=2, model="sonnet"))
    calls, clock = [], FakeClock()

    def headless(trig):
        calls.append(trig["repo"])
        clock.now += 1000                                  # the first repo spends the share
        return {"summary": "quiet"}, "raw"
    deps = SimpleNamespace(run_headless=headless)
    out = audit.run(st, deps, datetime(2026, 12, 4, 10, 0),
                    seams={"notify": lambda *a, **k: "sent"}, deadline=600.0, clock=clock)
    assert calls == ["A"] and out["audited"] == ["A"] and out["deferred"] == ["B"]
    seen = json.loads((sd / "audit-seen.json").read_text(encoding="utf-8"))
    assert "B" not in seen


def test_trajectory_harvest_defers_at_the_deadline_and_resumes_same_day(tmp_path, monkeypatch):
    from agentflow_loop import silver
    rows = [{"attempt_id": f"a{i}", "repo": "R"} for i in range(6)]
    monkeypatch.setattr(silver, "rows", lambda *a, **k: rows)
    staged = []
    monkeypatch.setattr(trajectory._records, "_materials", lambda *a, **k: {})
    monkeypatch.setattr(trajectory._records, "_claim_mark", lambda *a, **k: None)
    monkeypatch.setattr(trajectory._records, "_attempt_record",
                        lambda row, *a, **k: {**row, "kind": "attempt", "steps": [], "gaps": []})
    monkeypatch.setattr(trajectory._records, "_secret_hits", lambda r: 0)
    monkeypatch.setattr(trajectory._records, "_pairs", lambda r: [])
    monkeypatch.setattr(trajectory._records, "_coordinator_files", lambda *a, **k: [])
    monkeypatch.setattr(trajectory, "_stage_file",
                        lambda out_dir, aid, name, record, manifest, stats, **k:
                        staged.append(aid) or stats.update(written=stats["written"] + 1))
    monkeypatch.setattr(trajectory, "_install_name", lambda i: i)
    state = tmp_path / "state"
    seen = {"n": 0}

    def clock():
        seen["n"] += 1
        return 0.0 if seen["n"] <= 3 else 100.0           # three rows fit the budget
    now = datetime(2026, 12, 4, 9, 0)
    first = trajectory.harvest(tmp_path, state, SimpleNamespace(), projects_roots=[],
                               dispatch_log_dir=tmp_path, now=now, deadline=10.0, clock=clock)
    assert first["last_run"]["deferred"] is True
    assert staged == ["a0", "a1", "a2"] and first["resume"] == {"day": "2026-12-04", "row": 3}
    second = trajectory.harvest(tmp_path, state, SimpleNamespace(), projects_roots=[],
                                dispatch_log_dir=tmp_path, now=now)
    assert staged == ["a0", "a1", "a2", "a3", "a4", "a5"]
    assert second["last_run"]["deferred"] is False and "resume" not in second
    third = trajectory.harvest(tmp_path, state, SimpleNamespace(), projects_roots=[],
                               dispatch_log_dir=tmp_path, now=now + timedelta(days=1),
                               deadline=10.0, clock=lambda: 100.0)
    assert third["resume"]["row"] == 0                     # a new day starts from the top


def test_a_rerun_after_a_deferred_audit_stops_at_the_daily_cap(tmp_path):
    sd = tmp_path / "state"
    board_file = tmp_path / "projects.yaml"
    board_file.write_text("projects:\n" + "".join(
        f"  - {{name: {n}, tier: active, repo: me/{n}}}\n" for n in "ABC"), encoding="utf-8")
    st = SimpleNamespace(
        workspace=tmp_path / "ws", state_dir=sd, log_file=sd / "agentflow.log",
        board_file=board_file, protected=frozenset(),
        notifier="agentflow_loop.notify:FileNotifier",
        audit=SimpleNamespace(enabled=True, daily_at="00:00", repos_per_day=2, model="sonnet"))
    now = datetime(2026, 12, 4, 10, 0)
    calls, clock = [], FakeClock()

    def headless(trig):
        calls.append(trig["repo"])
        clock.now += 1000
        return {"summary": "quiet"}, "raw"
    deps = SimpleNamespace(run_headless=headless)
    seams = {"notify": lambda *a, **k: "sent"}
    first = audit.run(st, deps, now, seams=seams, deadline=600.0, clock=clock)
    assert first["audited"] == ["A"] and first["deferred"] == ["B"]
    second = audit.run(st, deps, now, seams=seams)             # the rerun, budget ample
    assert second["audited"] == ["B"] and "deferred" not in second
    third = audit.run(st, deps, now, seams=seams)              # cap (2) already reached today
    assert third["audited"] == [] and calls == ["A", "B"]
    next_day = audit.run(st, deps, now + timedelta(days=1), seams=seams)
    assert next_day["audited"] == ["C", "A"]
