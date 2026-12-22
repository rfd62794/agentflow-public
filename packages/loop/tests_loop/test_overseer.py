import json
import os
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import config, levels, overseer, spend, tick

NOW = datetime(2026, 9, 22, 10, 0)


def s(tmp_path, pulse=None, **kw):
    sd = tmp_path / "state"
    base = dict(workspace=tmp_path / "ws", state_dir=sd,
                log_file=sd / "agentflow.log", lock_file=sd / "tick.lock",
                brief_file=sd / "brief.md", dispatch_logs=sd / "dispatch_logs",
                devin_cli="devin.exe", protected=frozenset(),
                pulse=pulse or config.Pulse(), budget=None)
    base.update(kw)
    return SimpleNamespace(**base)


def fake_deps(directives=None, last_runs=None, pid_alive=lambda pid, proc_started=None: False):
    return SimpleNamespace(
        directives=lambda: list(directives or []), last_runs=lambda: dict(last_runs or {}),
        pid_alive=pid_alive)


def seams(**kw):
    base = dict(
        pid_alive=lambda pid, proc_started=None: False,
        deps=lambda settings: fake_deps(),
        spawn_overseer=lambda settings, prompt, reason="": {"spawned": True},
    )
    base.update(kw)
    return SimpleNamespace(**base)


def directive(label, repo="R", name="X.md", branch=None, assigned_to="claude", depends_on=()):
    return SimpleNamespace(queue_label=label, path=Path(name), repo=repo,
                           title=name, branch=branch, depends_on=depends_on,
                           assigned_to=assigned_to)


def blocked(name="X.md", **kw):
    """A Blocked row a beat can move: it has a branch (Blocked -> Review is open)."""
    return directive("Blocked", name=name, branch=kw.pop("branch", "directive/x"), **kw)


# --- opt-in and cadence ---------------------------------------------------------


def test_overseer_is_a_level_but_off_unless_opted_in(tmp_path):
    assert "overseer" in levels.LEVELS
    st_ = s(tmp_path, pulse=config.Pulse(levels=("flow",)))
    assert levels.due(st_, {}, NOW) == ["flow"]
    st_ = s(tmp_path, pulse=config.Pulse(levels=("overseer",)))
    assert levels.due(st_, {}, NOW) == ["overseer"]


def test_overseer_cadence_uses_overseer_minutes(tmp_path):
    st_ = s(tmp_path, pulse=config.Pulse(overseer_minutes=(45, 75)))
    seen, state = [], {}
    levels.schedule(st_, state, "overseer", NOW, rand=lambda lo, hi: seen.append((lo, hi)) or hi)
    assert seen == [(45, 75)]
    assert datetime.fromisoformat(state["next"]["overseer"]) == NOW + timedelta(minutes=75)


def test_pulse_config_parses_overseer_keys():
    p = config._pulse({"levels": ["flow", "overseer"], "overseer_minutes": 5,
                       "overseer_prompt": "docs/custom.md"})
    assert p.levels == ("flow", "overseer") and p.overseer_minutes == (5, 5)
    assert p.overseer_prompt == "docs/custom.md"


# --- beat gates -----------------------------------------------------------------


def test_a_paused_devin_budget_skips_the_beat_quietly(tmp_path, monkeypatch):
    monkeypatch.setattr(tick, "budget_gates", lambda st_, now, fn: (True, False))
    calls = []
    sm = seams(spawn_overseer=lambda *a, **k: calls.append(1))
    out = overseer.beat(s(tmp_path), {}, NOW, sm)
    assert out == {"spawned": False, "reason": "devin budget is paused"} and calls == []


def test_a_free_lane_open_still_pauses_the_beat(tmp_path, monkeypatch):
    """The beat spawns on the paid account default: a paid-closed/free-open
    picture opens the queue's dispatch lane but never the beat's."""
    monkeypatch.setattr(tick, "budget_gates", lambda st_, now, fn: (True, True))
    monkeypatch.setattr(spend, "current", lambda st_, now=None: "picture")
    monkeypatch.setattr(spend, "verdict", lambda picture, lane: {
        "ok": False, "reason": "weekly quota 100% used",
        "free_ok": True, "free_reason": "within ceilings"})
    calls = []
    sm = seams(spawn_overseer=lambda *a, **k: calls.append(1))
    out = overseer.beat(s(tmp_path), {}, NOW, sm)
    assert out == {"spawned": False, "reason": "devin budget is paused"} and calls == []


def test_a_live_previous_beat_skips(tmp_path, monkeypatch):
    monkeypatch.setattr(tick, "budget_gates", lambda *a, **k: (True, True))
    st_ = s(tmp_path)
    st_.state_dir.mkdir(parents=True)
    (st_.state_dir / overseer.PID_FILE).write_text("4242", encoding="utf-8")
    calls = []
    sm = seams(pid_alive=lambda pid, proc_started=None: pid == 4242,
               spawn_overseer=lambda *a, **k: calls.append(1))
    out = overseer.beat(st_, {}, NOW, sm)
    assert out["spawned"] is False and "4242" in out["reason"] and calls == []


def test_a_stale_pidfile_does_not_block(tmp_path, monkeypatch):
    monkeypatch.setattr(tick, "budget_gates", lambda *a, **k: (True, True))
    st_ = s(tmp_path)
    st_.state_dir.mkdir(parents=True)
    (st_.state_dir / overseer.PID_FILE).write_text("4242", encoding="utf-8")
    calls = []
    sm = seams(pid_alive=lambda pid, proc_started=None: False,
               deps=lambda st: fake_deps([blocked()]),
               spawn_overseer=lambda *a, **k: calls.append(1) or {"spawned": True})
    out = overseer.beat(st_, {}, NOW, sm)
    assert out["spawned"] is True and calls == [1]


def test_a_spawned_beat_reports_its_context_cap(tmp_path, monkeypatch):
    """The devin launcher takes no --max-turns; the cap is reported in the tick's
    log instead - a bound, never a kill switch."""
    monkeypatch.setattr(tick, "budget_gates", lambda *a, **k: (True, True))
    st_ = s(tmp_path)
    sm = seams(deps=lambda st: fake_deps([blocked()]),
               spawn_overseer=lambda *a, **k: {"spawned": True})
    assert overseer.beat(st_, {}, NOW, sm)["spawned"] is True
    log = (st_.state_dir / "agentflow.log").read_text(encoding="utf-8")
    assert "context cap 12 turns - reported, not enforced" in log


def test_a_quiet_workspace_spends_no_run(tmp_path, monkeypatch):
    monkeypatch.setattr(tick, "budget_gates", lambda *a, **k: (True, True))
    calls = []
    sm = seams(deps=lambda st: fake_deps(),
               spawn_overseer=lambda *a, **k: calls.append(1))
    out = overseer.beat(s(tmp_path), {}, NOW, sm)
    assert out == {"spawned": False, "reason": "quiet - nothing actionable"} and calls == []


def test_waiting_decisions_are_signal(tmp_path, monkeypatch):
    """Waiting decisions are still signal - now only the ones a delegate can move
    (Overseer_Pace_Signal: actionable-only). A requeueable Blocked row, one with a
    branch, is; a branchless one is Robert's (test_a_blocked_row_without_a_branch_is_roberts)."""
    monkeypatch.setattr(tick, "budget_gates", lambda *a, **k: (True, True))
    sm = seams(deps=lambda st: fake_deps([blocked(), directive("Done", name="D.md")]))
    out = overseer.beat(s(tmp_path), {}, NOW, sm)
    assert out["spawned"] is True and "delegate move" in out["reason"]


# --- the actionable-only signal ---------------------------------------------------


def test_a_review_only_waiting_set_is_no_signal(tmp_path, monkeypatch):
    """The 2026-09-24 22:41 shape: 23 Review rows waiting on merge. A beat cannot
    merge or mark Done, so none of it spends a run - the count still shows."""
    monkeypatch.setattr(tick, "budget_gates", lambda *a, **k: (True, True))
    rows = [directive("Review", name=f"R{i}.md", branch=f"b{i}") for i in range(23)]
    calls = []
    sm = seams(deps=lambda st: fake_deps(rows),
               spawn_overseer=lambda *a, **k: calls.append(1))
    out = overseer.beat(s(tmp_path), {}, NOW, sm)
    assert out == {"spawned": False, "reason": "quiet - nothing actionable (23 await Robert)"}
    assert calls == []


def test_the_signal_reports_what_it_excluded(tmp_path):
    rows = [blocked(), directive("Review", name="R.md", branch="b"),
            directive("Blocked", name="NoBranch.md")]
    sig = overseer.signal(s(tmp_path), seams(deps=lambda st: fake_deps(rows)))
    assert [r["file"] for r in sig["actionable"]] == ["X.md"]
    assert sig["awaiting"] == 2 and "2 await Robert" in sig["reason"]
    assert [r["file"] for r in sig["review"]] == ["R.md"]


def test_a_blocked_row_without_a_branch_is_roberts(tmp_path):
    """A delegate may not requeue (Blocked -> Queued is Robert's or the tick's
    auto-retry); with no branch there is no Blocked -> Review either."""
    sig = overseer.signal(s(tmp_path), seams(deps=lambda st: fake_deps([directive("Blocked")])))
    assert sig["actionable"] == [] and sig["reason"] is None and sig["awaiting"] == 1


def test_queued_rows_are_actionable_only_under_delegate_authority(tmp_path):
    rows = [directive("Queued", name="A.md"),
            directive("Queued", name="Robert.md", assigned_to="robert"),
            directive("Queued", name="Nobody.md", assigned_to="-"),
            directive("Queued", name="Gated.md", depends_on=("Other.md",))]
    deps = fake_deps(rows)
    deps.unmet = lambda repo, file: ["Other.md: Queued"] if file == "Gated.md" else []
    off = overseer.signal(s(tmp_path), seams(deps=lambda st: deps))
    assert off["actionable"] == []                          # no [queue] delegate opt-in
    on = overseer.signal(s(tmp_path, queue={"delegate": True}), seams(deps=lambda st: deps))
    assert [r["file"] for r in on["actionable"]] == ["A.md"]


def test_drafts_and_robert_rows_are_never_beat_material(tmp_path):
    rows = [directive("Draft", name="D.md"), blocked(name="B.md", assigned_to="robert")]
    sig = overseer.signal(s(tmp_path, queue={"delegate": True}),
                          seams(deps=lambda st: fake_deps(rows)))
    assert sig["actionable"] == [] and sig["reason"] is None


def test_an_unreadable_queue_is_quiet(tmp_path, monkeypatch):
    monkeypatch.setattr(tick, "budget_gates", lambda *a, **k: (True, True))

    def boom(st):
        raise OSError("no workspace")

    out = overseer.beat(s(tmp_path), {}, NOW, seams(deps=boom))
    assert out == {"spawned": False, "reason": "quiet - nothing actionable"}


def test_a_dead_dispatch_is_signal(tmp_path, monkeypatch):
    monkeypatch.setattr(tick, "budget_gates", lambda *a, **k: (True, True))
    dead = directive("In progress")
    # runner.last_runs keys are lowercase - the run_dead lookup must match that.
    deps = lambda st: fake_deps([dead], last_runs={("r", "x.md"): {"pid": 9}})
    out = overseer.beat(s(tmp_path), {}, NOW, seams(deps=deps))
    assert out["spawned"] is True and "died" in out["reason"]


def test_an_in_progress_run_that_is_alive_is_not_signal(tmp_path, monkeypatch):
    monkeypatch.setattr(tick, "budget_gates", lambda *a, **k: (True, True))
    live = directive("In progress")
    deps = lambda st: fake_deps([live], last_runs={("r", "x.md"): {"pid": 9, "proc_started": 1.0}},
                                pid_alive=lambda pid, proc_started=None: True)
    calls = []
    sm = seams(deps=deps, spawn_overseer=lambda *a, **k: calls.append(1))
    out = overseer.beat(s(tmp_path), {}, NOW, sm)
    assert out["spawned"] is False and calls == []


# --- devin-assigned dispatches: the supervisor's record is the verdict --------


def _devin_store(tmp_path, monkeypatch):
    """The harness's state dirs pointed at tmp_path, so a run record is a faked
    JSON file and nothing reads the install's real Devin state."""
    from devin_cli_mcp import config as devin_config
    monkeypatch.setattr(devin_config, "RUNS_DIR", tmp_path / "devin-runs")
    monkeypatch.setattr(devin_config, "LOGS_DIR", tmp_path / "devin-logs")


def _devin_record(tmp_path, **over):
    from devin_cli_mcp import runs as devin_runs
    fields = dict(
        session_id="s1", repo="R", directive="X.md", worktree=str(tmp_path),
        branch="b", model=None, pid=4321, started="2026-09-23T11:00:00",
        state="running", last_activity="2026-09-23T11:00:00")
    fields.update(over)
    devin_runs.save(devin_runs.RunRecord(**fields))


def _devin_directive():
    dead = directive("In progress")
    dead.assigned_to = "devin"
    return dead


def test_a_devin_run_the_supervisor_owns_is_not_signal(tmp_path, monkeypatch):
    """A `running` record backed by a live pid with a matching start time is a
    run the supervisor still owns - nothing for the beat's death policy."""
    from directive_queue_mcp import runner
    monkeypatch.setattr(runner, "pid_alive", lambda pid, proc_started=None: True)
    monkeypatch.setattr(runner, "_proc_started",
                        lambda pid: datetime(2026, 9, 23, 11, 0).timestamp())
    monkeypatch.setattr(tick, "budget_gates", lambda *a, **k: (True, True))
    _devin_store(tmp_path, monkeypatch)
    _devin_record(tmp_path, state="running")
    deps = lambda st: fake_deps([_devin_directive()],
                                last_runs={("r", "x.md"): {"pid": 9}})
    calls = []
    sm = seams(deps=deps, spawn_overseer=lambda *a, **k: calls.append(1))
    out = overseer.beat(s(tmp_path), {}, NOW, sm)
    assert out["spawned"] is False and calls == []


def test_a_devin_run_with_a_terminal_record_is_signal(tmp_path, monkeypatch):
    monkeypatch.setattr(tick, "budget_gates", lambda *a, **k: (True, True))
    _devin_store(tmp_path, monkeypatch)
    _devin_record(tmp_path, state="refused", resumes=2)
    deps = lambda st: fake_deps([_devin_directive()],
                                last_runs={("r", "x.md"): {"pid": 9}})
    out = overseer.beat(s(tmp_path), {}, NOW, seams(deps=deps))
    assert out["spawned"] is True and "died" in out["reason"]


def test_a_live_opencode_run_ignores_an_older_terminal_devin_record(tmp_path, monkeypatch):
    _devin_store(tmp_path, monkeypatch)
    _devin_record(tmp_path, state="refused", resumes=2)
    deps = fake_deps([_devin_directive()], last_runs={("r", "x.md"): {
        "pid": 9, "proc_started": 1.0, "agent": "opencode"}})
    assert not overseer._run_dead(_devin_directive(), deps,
                                  lambda pid, proc_started=None: True)


def test_a_devin_run_with_a_fresh_resume_log_is_not_signal(tmp_path, monkeypatch):
    """No readable record and a dead recorded pid, but the resume log is being
    written - a resumed run is alive however stale the dispatch log looks."""
    monkeypatch.setattr(tick, "budget_gates", lambda *a, **k: (True, True))
    _devin_store(tmp_path, monkeypatch)
    logs = tmp_path / "devin-logs"
    logs.mkdir()
    (logs / "r-x-resume1.log").write_text("resumed and working\n", encoding="utf-8")
    silent = tmp_path / "dispatch.log"
    silent.write_text("quiet\n", encoding="utf-8")
    old = datetime(2020, 1, 1).timestamp()
    os.utime(silent, (old, old))
    deps = lambda st: fake_deps([_devin_directive()],
                                last_runs={("r", "x.md"): {"pid": 9, "log": str(silent)}})
    calls = []
    sm = seams(deps=deps, spawn_overseer=lambda *a, **k: calls.append(1))
    out = overseer.beat(s(tmp_path), {}, NOW, sm)
    assert out["spawned"] is False and calls == []


def test_a_devin_run_with_no_record_and_silent_logs_is_signal(tmp_path, monkeypatch):
    monkeypatch.setattr(tick, "budget_gates", lambda *a, **k: (True, True))
    _devin_store(tmp_path, monkeypatch)
    (tmp_path / "devin-logs").mkdir()
    deps = lambda st: fake_deps([_devin_directive()],
                                last_runs={("r", "x.md"): {"pid": 9}})
    out = overseer.beat(s(tmp_path), {}, NOW, seams(deps=deps))
    assert out["spawned"] is True and "died" in out["reason"]


# --- the change fingerprint -------------------------------------------------------


def test_an_unchanged_waiting_set_skips_the_next_beat(tmp_path, monkeypatch):
    """A standing backlog must not spend a run every beat: the second beat over the
    same set returns 'unchanged since last beat' and never reaches the spawner."""
    monkeypatch.setattr(tick, "budget_gates", lambda *a, **k: (True, True))
    calls = []
    sm = seams(deps=lambda st: fake_deps([blocked(), directive("Review", name="R.md")]),
               spawn_overseer=lambda *a, **k: calls.append(1) or {"spawned": True})
    st_, state = s(tmp_path), {}
    first = overseer.beat(st_, state, NOW, sm)
    second = overseer.beat(st_, state, NOW, sm)
    assert first["spawned"] is True
    assert second == {"spawned": False, "reason": "unchanged since last beat"}
    assert calls == [1]


def test_a_changed_queue_label_spends_another_run(tmp_path, monkeypatch):
    monkeypatch.setattr(tick, "budget_gates", lambda *a, **k: (True, True))
    seen = {"label": "Blocked"}
    calls = []
    sm = seams(deps=lambda st: fake_deps([directive(seen["label"], branch="directive/x")]),
               spawn_overseer=lambda *a, **k: calls.append(1) or {"spawned": True})
    st_, state = s(tmp_path, queue={"delegate": True}), {}
    overseer.beat(st_, state, NOW, sm)
    seen["label"] = "Queued"                       # Robert requeued it; the set changed
    out = overseer.beat(st_, state, NOW, sm)
    assert out["spawned"] is True and calls == [1, 1]


def test_a_dead_dispatch_still_signals_over_a_review_backlog(tmp_path, monkeypatch):
    monkeypatch.setattr(tick, "budget_gates", lambda *a, **k: (True, True))
    rows = [directive("In progress"), directive("Review", name="R.md", branch="b")]
    deps = lambda st: fake_deps(rows, last_runs={("r", "x.md"): {"pid": 9}})
    out = overseer.beat(s(tmp_path), {}, NOW, seams(deps=deps))
    assert out["spawned"] is True
    assert out["reason"] == "1 dispatched run(s) died in place; 1 await Robert"


def test_non_actionable_churn_does_not_defeat_dedup(tmp_path, monkeypatch):
    """Review rows coming and going, a label shift on a Robert-only row, a new
    title or status-log line: none of it is in the actionable set, so none of it
    spends a second run."""
    monkeypatch.setattr(tick, "budget_gates", lambda *a, **k: (True, True))
    world = {"rows": [blocked(), directive("Review", name="R.md", branch="b")]}
    calls = []
    sm = seams(deps=lambda st: fake_deps(world["rows"]),
               spawn_overseer=lambda *a, **k: calls.append(1) or {"spawned": True})
    st_, state = s(tmp_path), {}
    assert overseer.beat(st_, state, NOW, sm)["spawned"] is True
    retitled = blocked()
    retitled.title = "A new title after a bookkeeping edit"
    retitled.status_log = ["2026-09-24 · devin-overseer · note"]
    world["rows"] = [retitled,
                     directive("Blocked", name="R.md"),                 # Review -> Blocked, no branch
                     directive("Review", name="S.md", branch="c"),      # a new Review row
                     directive("Queued", name="Q.md", assigned_to="robert")]
    out = overseer.beat(st_, state, NOW, sm)
    assert out == {"spawned": False, "reason": "unchanged since last beat"} and calls == [1]


def test_a_refused_spawn_does_not_store_the_fingerprint(tmp_path, monkeypatch):
    """spawn_overseer reporting spawned: False means no run left - so the fingerprint
    stays unset and the next beat retries the same set."""
    monkeypatch.setattr(tick, "budget_gates", lambda *a, **k: (True, True))
    calls = []
    outcomes = iter([{"spawned": False}, {"spawned": True}])
    sm = seams(deps=lambda st: fake_deps([blocked()]),
               spawn_overseer=lambda *a, **k: calls.append(1) or next(outcomes))
    st_, state = s(tmp_path), {}
    first = overseer.beat(st_, state, NOW, sm)
    assert first["spawned"] is False and "fingerprint" not in state["overseer"]
    assert state["overseer"].get("beats_today") == 0          # a refused spawn is not a beat
    second = overseer.beat(st_, state, NOW, sm)
    assert second["spawned"] is True and calls == [1, 1]


def test_the_fingerprint_is_order_independent():
    rows = [overseer._row(d) for d in (blocked(name="A.md"),
                                       directive("In progress", name="C.md"),
                                       directive("In progress", name="D.md", repo="S"))]
    assert overseer._fingerprint(rows) == overseer._fingerprint(rows[::-1])


def test_the_fingerprint_ignores_titles_and_logs_but_not_branches():
    a, b = blocked(), blocked()
    b.title, b.status_log = "Retitled", ["a bookkeeping line"]
    assert overseer._fingerprint([overseer._row(a)]) == overseer._fingerprint([overseer._row(b)])
    c = blocked(branch="directive/other")
    assert overseer._fingerprint([overseer._row(a)]) != overseer._fingerprint([overseer._row(c)])


# --- adaptive cadence and caps -------------------------------------------------


def _pace_settings(tmp_path, **kw):
    return s(tmp_path, pulse=config.Pulse(levels=("overseer",), **kw))


def test_cadence_is_the_baseline_with_no_history(tmp_path):
    assert overseer.cadence(_pace_settings(tmp_path), {}) == (15, 30)


def test_a_spawned_beat_escalates_the_next_check_then_quiet_releases_it(tmp_path, monkeypatch):
    monkeypatch.setattr(tick, "budget_gates", lambda *a, **k: (True, True))
    st_, state = _pace_settings(tmp_path), {}
    sm = seams(deps=lambda st: fake_deps([blocked()]))
    assert overseer.beat(st_, state, NOW, sm)["spawned"] is True
    assert overseer.cadence(st_, state) == (5, 5)
    nxt = {}
    levels.schedule(st_, {**state, "next": nxt}, "overseer", NOW, rand=lambda lo, hi: hi)
    assert datetime.fromisoformat(nxt["overseer"]) == NOW + timedelta(minutes=5)
    overseer.beat(st_, state, NOW + timedelta(minutes=5), sm)      # same set: a quiet check
    assert overseer.cadence(st_, state) == (15, 30)


def test_consecutive_quiet_checks_back_off_to_the_quiet_cadence(tmp_path, monkeypatch):
    monkeypatch.setattr(tick, "budget_gates", lambda *a, **k: (True, True))
    st_, state = _pace_settings(tmp_path), {}
    world = {"rows": []}
    sm = seams(deps=lambda st: fake_deps(world["rows"]))
    for i in range(2):
        overseer.beat(st_, state, NOW + timedelta(minutes=30 * i), sm)
        assert overseer.cadence(st_, state) == (15, 30)
    overseer.beat(st_, state, NOW + timedelta(minutes=60), sm)
    assert state["overseer"]["quiet_streak"] == 3
    assert overseer.cadence(st_, state) == (60, 60)
    world["rows"] = [blocked()]                                     # work appears
    assert overseer.beat(st_, state, NOW + timedelta(minutes=120), sm)["spawned"] is True
    assert state["overseer"]["quiet_streak"] == 0 and overseer.cadence(st_, state) == (5, 5)


def test_the_cadence_keys_are_configurable(tmp_path):
    st_ = _pace_settings(tmp_path, overseer_escalate_minutes=7, overseer_quiet_minutes=90,
                         overseer_quiet_threshold=2)
    assert overseer.cadence(st_, {"overseer": {"escalate": True}}) == (7, 7)
    assert overseer.cadence(st_, {"overseer": {"quiet_streak": 2}}) == (90, 90)


def _changing_world():
    """A deps seam whose actionable set changes on every read - every check is new work."""
    n = {"i": 0}

    def deps(st):
        n["i"] += 1
        return fake_deps([blocked(name=f"B{n['i']}.md")])
    return deps


def test_the_daily_cap_stops_beats_and_resets_at_local_midnight(tmp_path, monkeypatch):
    monkeypatch.setattr(tick, "budget_gates", lambda *a, **k: (True, True))
    st_, state = _pace_settings(tmp_path, overseer_max_beats_per_day=3,
                                overseer_max_beats_per_hour=99), {}
    calls = []
    sm = seams(deps=_changing_world(),
               spawn_overseer=lambda *a, **k: calls.append(1) or {"spawned": True})
    for i in range(3):
        assert overseer.beat(st_, state, NOW + timedelta(minutes=10 * i), sm)["spawned"] is True
    out = overseer.beat(st_, state, NOW + timedelta(hours=2), sm)
    assert out == {"spawned": False, "reason": "daily beat cap reached (3)"} and len(calls) == 3
    late = datetime(2026, 9, 22, 23, 59)
    assert overseer.beat(st_, state, late, sm)["spawned"] is False
    after_midnight = datetime(2026, 9, 23, 0, 1)
    assert overseer.beat(st_, state, after_midnight, sm)["spawned"] is True
    assert state["overseer"]["beats_today"] == 1 and state["overseer"]["day"] == "2026-09-23"


def test_the_hourly_cap_holds_escalation_to_six_an_hour(tmp_path, monkeypatch):
    monkeypatch.setattr(tick, "budget_gates", lambda *a, **k: (True, True))
    st_, state = _pace_settings(tmp_path), {}
    sm = seams(deps=_changing_world())
    spawned = [overseer.beat(st_, state, NOW + timedelta(minutes=5 * i), sm)["spawned"]
               for i in range(12)]
    assert spawned == [True] * 6 + [False] * 6
    assert overseer.beat(st_, state, NOW + timedelta(minutes=61), sm)["spawned"] is True


def test_the_pace_survives_a_levels_json_round_trip(tmp_path):
    path = tmp_path / "levels.json"
    levels._save(path, {"next": {}, "overseer": {"fingerprint": "abc", "beats_today": 4}})
    assert levels._load(path)["overseer"] == {"fingerprint": "abc", "beats_today": 4}


def test_pulse_config_parses_the_pace_keys():
    p = config._pulse({"overseer_escalate_minutes": 3, "overseer_quiet_minutes": 45,
                       "overseer_quiet_threshold": 4, "overseer_max_beats_per_day": 20,
                       "overseer_max_beats_per_hour": 4})
    assert (p.overseer_escalate_minutes, p.overseer_quiet_minutes) == (3, 45)
    assert (p.overseer_quiet_threshold, p.overseer_max_beats_per_day,
            p.overseer_max_beats_per_hour) == (4, 20, 4)
    d = config.Pulse()
    assert d.overseer_minutes == (15, 30) and d.overseer_escalate_minutes == 5
    assert d.overseer_quiet_minutes == 60 and d.overseer_quiet_threshold == 3
    assert d.overseer_max_beats_per_day == 40
    with pytest.raises(config.ConfigError):
        config._pulse({"overseer_max_beats_per_day": 0})
    with pytest.raises(config.ConfigError):
        config._pulse({"overseer_quiet_threshold": 2.5})


# --- the Review backlog goes to attention, once per change -----------------------


def test_the_review_backlog_is_nudged_once_per_change(tmp_path):
    st_, state, sent = s(tmp_path), {}, []
    notify = lambda text, urgent=False: sent.append(text) or "sent"
    rows = [directive("Review", name=f"R{i}.md", branch="b") for i in range(3)]
    first = overseer.review_nudge(st_, state, rows, notify)
    again = overseer.review_nudge(st_, state, rows, notify)
    assert first["nudged"] is True and again["nudged"] is False and len(sent) == 1
    assert "3 await your merge" in sent[0]
    overseer.review_nudge(st_, state, rows[:2], notify)                 # one merged: a change
    assert len(sent) == 2


def test_the_review_nudge_rides_the_digest_when_it_went_out(tmp_path):
    st_, state, sent = s(tmp_path), {}, []
    notify = lambda text, urgent=False: sent.append(text) or "sent"
    rows = [directive("Review", name="R.md", branch="b")]
    out = overseer.review_nudge(st_, state, rows, notify, digest_sent=True)
    assert out["nudged"] is False and sent == [] and state["overseer"]["review_fp"]
    assert overseer.review_nudge(st_, state, rows, notify)["nudged"] is False


def test_a_failed_nudge_is_retried(tmp_path):
    st_, state = s(tmp_path), {}
    rows = [directive("Review", name="R.md", branch="b")]
    assert overseer.review_nudge(st_, state, rows, lambda t, urgent=False: "failed")["nudged"] is False
    assert overseer.review_nudge(st_, state, rows, lambda t, urgent=False: "sent")["nudged"] is True


def test_the_attention_level_carries_the_review_nudge(tmp_path, monkeypatch):
    monkeypatch.setitem(vars(tick), "decisions_pass", lambda *a: {"sent": False})
    sent = []
    notifier = SimpleNamespace(notify=lambda text, urgent=False: sent.append(text) or "sent")
    rows = [directive("Review", name="R.md", branch="b")]
    sm = seams(deps=lambda st: fake_deps(rows), notifier=lambda st: notifier)
    st_ = s(tmp_path, pulse=config.Pulse(levels=("attention", "overseer")))
    state = {}
    out = levels.attention(st_, state, NOW, sm)
    assert out["review"]["nudged"] is True and len(sent) == 1
    out = levels.attention(st_, state, NOW + timedelta(hours=2), sm)
    assert out["review"]["nudged"] is False and len(sent) == 1


# --- the prompt -----------------------------------------------------------------


def test_the_prompt_carries_the_brief_the_standing_prompt_and_the_signal(tmp_path, monkeypatch):
    monkeypatch.setattr(tick, "budget_gates", lambda *a, **k: (True, True))
    st_ = s(tmp_path, pulse=config.Pulse(overseer_prompt=str(tmp_path / "standing.md")))
    (tmp_path / "standing.md").write_text("STANDING ORDERS", encoding="utf-8")
    st_.brief_file.parent.mkdir(parents=True, exist_ok=True)
    st_.brief_file.write_text("THE BRIEF", encoding="utf-8")
    seen = {}
    sm = seams(deps=lambda st: fake_deps([blocked()]),
               spawn_overseer=lambda st, prompt, reason="": seen.update(prompt=prompt)
               or {"spawned": True})
    out = overseer.beat(st_, {}, NOW, sm)
    assert out["spawned"] is True
    text = Path(seen["prompt"]).read_text(encoding="utf-8")
    assert "THE BRIEF" in text and "STANDING ORDERS" in text and out["reason"] in text


def test_the_prompt_includes_the_granted_surface(tmp_path, monkeypatch):
    monkeypatch.setattr(tick, "budget_gates", lambda *a, **k: (True, True))
    st_ = s(tmp_path, pulse=config.Pulse(overseer_prompt=str(tmp_path / "standing.md")))
    (tmp_path / "standing.md").write_text("STANDING ORDERS", encoding="utf-8")
    seen = {}
    sm = seams(deps=lambda st: fake_deps([blocked()]),
               spawn_overseer=lambda st, prompt, reason="": seen.update(prompt=prompt)
               or {"spawned": True})
    out = overseer.beat(st_, {}, NOW, sm)
    text = Path(seen["prompt"]).read_text(encoding="utf-8")
    assert "You may " in text and "ENDS the run" in text
    assert "uv run agentflow" in text or "uv run pytest" in text


def test_a_missing_prompt_file_still_beats(tmp_path, monkeypatch):
    monkeypatch.setattr(tick, "budget_gates", lambda *a, **k: (True, True))
    st_ = s(tmp_path, pulse=config.Pulse(overseer_prompt="docs/nope.md"))
    sm = seams(deps=lambda st: fake_deps([blocked()]))
    out = overseer.beat(st_, {}, NOW, sm)
    assert out["spawned"] is True                       # the fallback prompt carries the rules


# --- the spawn -------------------------------------------------------------------


def test_spawn_is_detached_hidden_and_carries_no_dispatch_marker(tmp_path, monkeypatch):
    from directive_queue_mcp import runner
    captured = {}
    monkeypatch.setattr(runner, "write_devin_config", lambda p: p)
    monkeypatch.setattr(runner, "clean_env",
                        lambda: {"AGENTFLOW_DISPATCHED": "1", "PATH": "x", "HOME": "h"})

    class FakeProc:
        pid = 7777

    def fake_popen(argv, **kw):
        captured.update(kw)
        captured["argv"] = argv
        return FakeProc()

    monkeypatch.setattr(overseer.subprocess, "Popen", fake_popen)
    st_ = s(tmp_path)
    out = overseer.spawn_overseer(st_, tmp_path / "prompt.md")
    argv = captured["argv"]
    assert argv[0] == "devin.exe" and argv[-1] == "-p"
    assert "--prompt-file" in argv and "--resume" not in argv      # fresh session per beat
    assert "--config" in argv and "--mcp-config" not in argv       # no MCP config is passed
    assert captured["stdin"] == subprocess.DEVNULL
    assert captured["env"].get("AGENTFLOW_DISPATCHED") is None     # the delegate is not downgraded
    assert captured["env"]["PATH"] == "x"
    if overseer._DETACH:
        assert captured["creationflags"] & overseer._DETACH
        assert captured["creationflags"] & overseer._NO_WINDOW
    assert out["pid"] == 7777 and out["log"].endswith(".log")
    assert (st_.state_dir / overseer.PID_FILE).read_text() == "7777"
    assert Path(out["log"]).parent == st_.dispatch_logs            # inspectable like a dispatch


def test_the_overseer_config_adds_its_own_allow_tier(tmp_path, monkeypatch):
    """A beat gets the queue's full read/route surface plus the read-only agentflow
    commands - but never mark_done, which stays Robert's by permission too."""
    import json

    from directive_queue_mcp import runner

    def fake_writer(p):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"permissions": {"allow": ["Exec(git)"], "deny": []}}),
                     encoding="utf-8")
        return p

    monkeypatch.setattr(runner, "write_devin_config", fake_writer)
    st_ = s(tmp_path)
    cfg = overseer._overseer_config(st_)
    allow = json.loads(cfg.read_text(encoding="utf-8"))["permissions"]["allow"]
    for rule in overseer.OVERSEER_EXTRA_ALLOW:
        assert rule in allow
    assert "Exec(git)" in allow                                     # base tier preserved
    assert not any("mark_done" in r for r in allow)
    assert f"Read({st_.dispatch_logs}/**)" in allow                 # beats tail dead-run logs


def test_the_beat_reads_and_sends_mail_as_devin_overseer(tmp_path, monkeypatch):
    from directive_queue_mcp import mailbox_client, runner
    captured = {}
    monkeypatch.setattr(runner, "write_devin_config", lambda p: p)
    monkeypatch.setattr(runner, "clean_env", lambda: {"PATH": "x"})
    monkeypatch.setattr(mailbox_client, "run_env",
                        lambda name: {"AGENTFLOW_AGENT": name, "AGENTFLOW_MAILBOX_HUB": "http://h:8789"})

    class FakeProc:
        pid = 1

    monkeypatch.setattr(overseer.subprocess, "Popen",
                        lambda argv, **kw: captured.update(kw) or FakeProc())
    overseer.spawn_overseer(s(tmp_path), tmp_path / "prompt.md")
    assert captured["env"]["AGENTFLOW_AGENT"] == "devin-overseer"
    assert captured["env"]["AGENTFLOW_MAILBOX_HUB"] == "http://h:8789"


def test_the_beat_runs_the_cli_as_devin_overseer_even_without_a_mailbox(tmp_path, monkeypatch):
    # The CLI's --as default reads DQ_ACTOR; without it the beat's `agentflow` calls
    # were logged as robert-claude-<install> (2026-09-24, Tower).
    from directive_queue_mcp import mailbox_client, runner
    captured = {}
    monkeypatch.setattr(runner, "write_devin_config", lambda p: p)
    monkeypatch.setattr(runner, "clean_env", lambda: {"PATH": "x", "DQ_ACTOR": "robert-claude"})
    monkeypatch.setattr(mailbox_client, "run_env", lambda name: {})

    class FakeProc:
        pid = 1

    monkeypatch.setattr(overseer.subprocess, "Popen",
                        lambda argv, **kw: captured.update(kw) or FakeProc())
    overseer.spawn_overseer(s(tmp_path), tmp_path / "prompt.md")
    assert captured["env"]["DQ_ACTOR"] == "devin-overseer"
