"""The flow level's per-step wall-clock budget (Flow_Watch_Step_Budget).

[pulse] watch_budget_s gives the watch step a cooperative cap: behind and
peer_events always run (the dispatch gate's freshness evidence), and the
deferrable phases run oldest-last-run first so a phase the pass cannot reach
keeps its seen state and sorts first next pass - visible as summary
["deferred"], then as skipped_watch on the level result and in levels.json.
The queue lane's row loop gets the same yield/resume treatment: its share of
the level hard stop, then out["deferred_rows"] naming what waits. A step that
ignores its budget is still cut by the step bound; only tier-1 work may
hard-stop the level.
"""

import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import config, hard_stop, levels, pulse, stall_checks
from agentflow_loop.pulse_steps import queue as queue_steps

NOW = datetime(2026, 11, 20, 12, 0)
REPO = Path("C:/Github/AgentFlow")


@pytest.fixture(autouse=True)
def _no_live_workers():
    """_LIVE_DOCTOR/_LIVE_STEPS/_LIVE_WORKERS are module-global for the same
    reason: an abandoned worker outlives its pass, so tests must not inherit
    one another's 'alive' fakes (incl. leftovers other test files planted -
    under xdist they share this process)."""
    pulse._LIVE_DOCTOR.clear()
    levels._LIVE_STEPS.clear()
    levels._LIVE_WORKERS.clear()
    yield
    pulse._LIVE_DOCTOR.clear()
    levels._LIVE_STEPS.clear()
    levels._LIVE_WORKERS.clear()


def s(tmp_path, pulse_=None, **kw):
    sd = tmp_path / "state"
    base = dict(workspace=tmp_path / "ws", state_dir=sd,
                log_file=sd / "agentflow.log", lock_file=sd / "tick.lock",
                state_file=sd / "state.json", inbox=sd / "inbox",
                processing=sd / "processing", done=sd / "done",
                reviews=sd / "reviews", alive_file=sd / "resident.alive",
                protected=frozenset(), pulse=pulse_ or config.Pulse(),
                board_file=None)
    base.update(kw)
    return SimpleNamespace(**base)


class Notes:
    def __init__(self):
        self.lines = []

    def notify(self, text, *, urgent=False):
        self.lines.append(text)
        return "sent"


def fake_git(remotes=("origin",), behind=None):
    """subprocess.run stand-in for `git -C <repo> ...`, as test_pulse's."""
    behind = behind if behind is not None else {}

    def run(cmd, **kw):
        args = cmd[3:]
        if args[0] == "remote":
            return SimpleNamespace(returncode=0, stdout="\n".join(remotes) + "\n")
        if args[0] == "fetch":
            return SimpleNamespace(returncode=0, stdout="")
        if args[0] == "rev-list":
            remote = args[-1].split("...")[1].split("/")[0]
            ahead, back = behind.get(remote, (0, 0))
            return SimpleNamespace(returncode=0, stdout=f"{ahead}\t{back}\n")
        return SimpleNamespace(returncode=0, stdout="")

    return run


class _PopenFake:
    """subprocess.Popen stand-in around the synchronous fake_git run function."""

    def __init__(self, run, cmd, kw):
        self._run, self._cmd, self._kw = run, cmd, kw
        self.args = cmd
        self.pid = 4242
        self.started = 100.0
        self.returncode = None

    def communicate(self, input=None, timeout=None):
        result = self._run(self._cmd, **self._kw)
        self.returncode = result.returncode
        return result.stdout, getattr(result, "stderr", "")

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode


def popen_fake(run):
    return lambda cmd, **kw: _PopenFake(run, cmd, kw)


class _DoneWorker:
    """run_level's spawn seam: runs the body inline, then reports done - a
    worker that always finished inside its share, no thread, no sleep."""

    def __init__(self, target):
        target()

    def wait(self, timeout_s):
        return True


class _HungWorker:
    """The same seam answering wait() -> False forever: 'the body never
    returned' - and _worker_alive reads it as still running on later passes."""

    def __init__(self, target):
        target()

    def wait(self, timeout_s):
        return False


class _Clock:
    def __init__(self, t=0.0):
        self.t = t

    def __call__(self):
        return self.t


def run_pulse(st, notes, **kw):
    kw.setdefault("scan", lambda ws: [])
    kw.setdefault("last_runs", lambda: {})
    kw.setdefault("pid_alive", lambda pid, proc_started=None: False)
    return pulse.run(st, notifier=notes, repo=REPO, **kw)


def seams(**kw):
    base = dict(
        task_state=lambda name: "Running",
        notifier=lambda settings: Notes(),
        enough_ram=lambda settings: (True, ""),
        snapshot=lambda settings, now: None,
        watch=lambda settings, notifier: {"behind": {"origin": 0}},
        deps=lambda settings: SimpleNamespace(
            directives=lambda: [], last_runs=lambda: {},
            pid_alive=lambda pid: False),
        pid_alive=lambda pid: False,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def accounts_ok(st_):
    st_.state_dir.mkdir(parents=True, exist_ok=True)
    (st_.state_dir / "accounts-ok").write_text(NOW.isoformat(), encoding="utf-8")


# --- the knob ----------------------------------------------------------------


def test_watch_budget_s_defaults_to_90_and_0_disables(tmp_path):
    from agentflow_loop import config as cfg
    assert cfg.Pulse().watch_budget_s == 90
    good = (f'[install]\nname = "test"\nworkspace = "{(tmp_path / "ws").as_posix()}"\n'
            f'state_dir = "{(tmp_path / "state").as_posix()}"\n'
            '[approvers]\nhumans = ["robert"]\n'
            '[accounts.claude]\nauth_method = "claude.ai"\norg_id = "org-1"\n'
            '[accounts.devin]\nteam_id = "team-1"\n')
    path = tmp_path / "agentflow.toml"
    path.write_text(good, encoding="utf-8")
    assert cfg.load(path).pulse.watch_budget_s == 90
    path.write_text(good + '\n[pulse]\nwatch_budget_s = 45\n', encoding="utf-8")
    assert cfg.load(path).pulse.watch_budget_s == 45
    path.write_text(good + '\n[pulse]\nwatch_budget_s = 0\n', encoding="utf-8")
    assert cfg.load(path).pulse.watch_budget_s == 0


def test_step_kill_grace_and_publish_budget_load_with_their_defaults(tmp_path):
    from agentflow_loop import config as cfg
    good = (f'[install]\nname = "test"\nworkspace = "{(tmp_path / "ws").as_posix()}"\n'
            f'state_dir = "{(tmp_path / "state").as_posix()}"\n'
            '[approvers]\nhumans = ["robert"]\n'
            '[accounts.claude]\nauth_method = "claude.ai"\norg_id = "org-1"\n'
            '[accounts.devin]\nteam_id = "team-1"\n')
    path = tmp_path / "agentflow.toml"
    path.write_text(good, encoding="utf-8")
    loaded = cfg.load(path)
    assert loaded.pulse.step_kill_grace_s == 30
    assert loaded.collective_publish_budget_s == 120
    path.write_text(good + '\n[pulse]\nstep_kill_grace_s = 0\n'
                    '\n[collective]\npublish_budget_s = 45\n', encoding="utf-8")
    loaded = cfg.load(path)
    assert loaded.pulse.step_kill_grace_s == 0
    assert loaded.collective_publish_budget_s == 45


def test_the_watch_step_bound_keeps_the_240s_floor(tmp_path):
    """watch_budget_s is the SOFT budget - the pass yields there. The step
    bound stays at the old 240s FLOW_STEP_BUDGET_S bound: behind and
    peer_events do not yield, so a tighter bound could cut a healthy pass
    and close the dispatch lane where it stayed open before (review
    should-fix #3). A bigger configured budget raises the bound to budget +
    tail slack; a 0 knob is the floor alone; the 300s level stop is
    untouched either way."""
    st90 = s(tmp_path, pulse_=config.Pulse(watch_budget_s=90))
    assert levels._watch_hard_stop_s(st90) == levels.FLOW_STEP_BUDGET_S["watch"]
    st230 = s(tmp_path, pulse_=config.Pulse(watch_budget_s=230))
    assert levels._watch_hard_stop_s(st230) == 260.0
    st0 = s(tmp_path, pulse_=config.Pulse(watch_budget_s=0))
    assert levels._watch_hard_stop_s(st0) == levels.FLOW_STEP_BUDGET_S["watch"]
    assert config.Pulse().level_hard_stop_s["flow"] == 300


# --- pulse.run's cooperative budget ------------------------------------------


def test_a_spent_watch_budget_defers_every_phase_but_keeps_freshness(
        tmp_path, monkeypatch):
    """budget_s=0: behind and peer_events still ran (the gate's evidence), and
    every deferrable phase is named in summary['deferred'] - the rows the flow
    level turns into skipped_watch."""
    st_, notes = s(tmp_path), Notes()
    monkeypatch.setattr(pulse.subprocess, "Popen", popen_fake(fake_git()))
    out = run_pulse(st_, notes, budget_s=0)
    assert out["behind"] == {"origin": 0}
    names = [row["phase"] for row in out["deferred"]]
    assert names == ["dead_dispatches", "doctor_findings", "stale_worktrees"]
    assert all(row["reason"] == "watch budget spent" for row in out["deferred"])


def test_a_deferred_phase_keeps_its_seen_state(tmp_path, monkeypatch):
    """A finding already announced is not re-announced just because the pass
    could not reach the phase that would re-check it."""
    st_, notes = s(tmp_path), Notes()
    monkeypatch.setattr(pulse.subprocess, "Popen", popen_fake(fake_git()))
    pulse._save_seen(st_.state_dir / pulse.SEEN_FILE,
                     {"dead": {"R/Dead.md": "7"},
                      "behind": {}, "doctor": {"old finding": True},
                      "worktrees": {"wt1": "b"}, "divergence": {},
                      "peer_main": {}})
    out = run_pulse(st_, notes, budget_s=0)
    assert out["deferred"] and notes.lines == []          # nothing re-announced
    seen = json.loads((st_.state_dir / pulse.SEEN_FILE).read_text())
    assert seen["dead"] == {"R/Dead.md": "7"}
    assert seen["doctor"] == {"old finding": True}
    assert seen["worktrees"] == {"wt1": "b"}


def test_deferred_phases_rotate_to_the_front_next_pass(tmp_path, monkeypatch):
    """The resume-next-pass rule: phases the budget skipped sort oldest-first
    on the following pass (pulse-phases.json), so a tight budget rotates
    through the work instead of starving the same tail."""
    st_, notes = s(tmp_path), Notes()
    monkeypatch.setattr(pulse.subprocess, "Popen", popen_fake(fake_git()))
    calls = []
    clock = _Clock()

    def dead(*a, **k):
        calls.append("dead")
        clock.t += 150.0           # the scan eats the whole 100s share
        return []

    monkeypatch.setattr(pulse, "_dead_dispatches", dead)
    monkeypatch.setattr(pulse.checks, "doctor_findings",
                        lambda *a, **k: calls.append("doctor") or [])
    monkeypatch.setattr(pulse.checks, "stale_worktrees",
                        lambda *a, **k: calls.append("stale") or [])

    out1 = run_pulse(st_, notes, budget_s=100, clock=clock, spawn=_DoneWorker)
    assert calls == ["dead"]
    assert [row["phase"] for row in out1["deferred"]] == \
        ["doctor_findings", "stale_worktrees"]

    calls.clear()
    clock.t = 0.0
    out2 = run_pulse(st_, notes, budget_s=100, clock=clock, spawn=_DoneWorker)
    assert calls == ["doctor", "stale", "dead"]          # unreached work first
    assert "deferred" not in out2


def test_a_doctor_phase_past_its_share_finishes_detached(tmp_path, monkeypatch):
    """doctor_findings has no internal bound: at its share it detaches instead
    of dying, keeps its slot against pile-up, and the findings file it writes
    is what the next pass reads - deferred work, never dropped work."""
    st_, notes = s(tmp_path), Notes()
    monkeypatch.setattr(pulse.subprocess, "Popen", popen_fake(fake_git()))
    monkeypatch.setattr(pulse.checks, "doctor_findings",
                        lambda *a, **k: ["stale ledger"])

    out1 = run_pulse(st_, notes, budget_s=100, spawn=_HungWorker)
    rows = {r["phase"]: r["reason"] for r in out1["deferred"]}
    assert "doctor_findings" in rows and "detached" in rows["doctor_findings"]
    assert pulse._LIVE_DOCTOR.get("worker") is not None    # the slot is held

    # The 'detached' worker wrote its findings file during the fake spawn;
    # the next pass reads last-known while the worker still runs.
    out2 = run_pulse(st_, notes, budget_s=100, spawn=_HungWorker)
    rows = {r["phase"]: r["reason"] for r in out2["deferred"]}
    assert rows["doctor_findings"] == "previous pass still running"
    assert out2["doctor"] == ["stale ledger"]              # last-known stands in


def test_a_detached_doctor_is_neither_grace_waited_nor_tree_killed(tmp_path, monkeypatch):
    """The detach contract (Hard_Stop_Step_Tree_Kill 3.5): a doctor past its
    share is abandoned at once - no step_kill_grace_s wait inside the watch
    share - and the subprocess it registered is never tree-killed; it keeps
    its own timeout."""
    from agentflow_loop import hard_stop
    st_, notes = s(tmp_path), Notes()
    monkeypatch.setattr(pulse.subprocess, "Popen", popen_fake(fake_git()))
    kills, waits = [], []

    class Child:
        pid, started = 6060, 50.0

        def poll(self):
            return None

    def doctor(*a, **k):
        hard_stop.register_child(Child())
        return ["slow finding"]

    class Hung(_HungWorker):
        def wait(self, timeout_s):
            waits.append(timeout_s)
            return False

    monkeypatch.setattr(pulse.checks, "doctor_findings", doctor)
    monkeypatch.setattr(hard_stop, "_pid_alive", lambda pid, started=None: True)
    monkeypatch.setattr(hard_stop, "_kill_tree", kills.append)
    out = run_pulse(st_, notes, budget_s=100, spawn=Hung)
    rows = {r["phase"]: r["reason"] for r in out["deferred"]}
    assert "detached" in rows["doctor_findings"]
    assert len(waits) == 1                    # the share only, no grace wait
    assert kills == []


def test_an_outer_hard_stop_never_reaps_the_detached_doctors_children(tmp_path, monkeypatch):
    """The doctor runs inside the watch step inside the flow level. When that
    enclosing worker is hard-stopped, it reaps its own child but not the one
    the detached doctor spawned - the detach contract holds at every layer."""
    from agentflow_loop import hard_stop
    st_ = s(tmp_path)
    kills = []

    class Child:
        def __init__(self, pid):
            self.pid, self.started = pid, 1.0

        def poll(self):
            return None

    def doctor(*a, **k):
        hard_stop.register_child(Child(6060))
        return ["slow finding"]

    def watch_step():
        hard_stop.register_child(Child(8080))
        pulse._doctor_findings(st_, scan=lambda ws: [], share_s=5, spawn=_HungWorker)

    monkeypatch.setattr(pulse.checks, "doctor_findings", doctor)
    monkeypatch.setattr(hard_stop, "_pid_alive", lambda pid, started=None: True)
    monkeypatch.setattr(hard_stop, "_kill_tree", kills.append)
    out = hard_stop.run_level(watch_step, timeout_s=10, kill_grace_s=0,
                              clock=_Clock(), spawn=_HungWorker)
    assert out.timed_out and out.error is None
    assert kills == [8080]


def test_a_finished_detached_doctor_is_read_not_rerun(tmp_path, monkeypatch):
    """The review's nit: a detached doctor worker that finished between
    passes is consumed through DOCTOR_FILE, not re-run - the phase's whole
    point was that a full doctor.checks is too expensive to pay twice."""
    st_, notes = s(tmp_path), Notes()
    monkeypatch.setattr(pulse.subprocess, "Popen", popen_fake(fake_git()))
    calls = []
    monkeypatch.setattr(
        pulse.checks, "doctor_findings",
        lambda *a, **k: calls.append("doctor") or ["fresh finding"])

    # Pass 1 detaches - the fake's inline body already wrote DOCTOR_FILE.
    out1 = run_pulse(st_, notes, budget_s=100, spawn=_HungWorker)
    assert calls == ["doctor"]
    rows = {r["phase"]: r["reason"] for r in out1["deferred"]}
    assert "detached" in rows["doctor_findings"]

    # The worker then exited on its own: wait(0) answers 'done' now.
    pulse._LIVE_DOCTOR["worker"] = _DoneWorker(lambda: None)

    # Pass 2 consumes the file the worker left - no second doctor.checks.
    out2 = run_pulse(st_, notes, budget_s=100, spawn=_HungWorker)
    assert calls == ["doctor"]
    assert out2["doctor"] == ["fresh finding"]
    assert not any(r["phase"] == "doctor_findings"
                   for r in out2.get("deferred", []))


def test_a_completed_watch_reports_no_deferred_rows(tmp_path, monkeypatch):
    """Under budget, exactly as before: every phase runs, no 'deferred' key,
    the summary is the same shape the pulse always returned."""
    st_, notes = s(tmp_path), Notes()
    monkeypatch.setattr(pulse.subprocess, "Popen", popen_fake(fake_git()))
    monkeypatch.setattr(pulse.checks, "doctor_findings",
                        lambda *a, **k: ["one finding"])
    out = run_pulse(st_, notes)                        # budget_s=None: legacy
    assert "deferred" not in out and out["doctor"] == ["one finding"]
    assert "one finding" in notes.lines[0]
    out = run_pulse(st_, notes, budget_s=300, spawn=_DoneWorker)
    assert "deferred" not in out


# --- the flow level -----------------------------------------------------------


def test_deferred_watch_phases_land_on_the_result_and_levels_json(tmp_path):
    """summary['deferred'] becomes out['skipped_watch'] plus a streaked
    levels.json record - the same visibility pattern skipped_tier2 uses."""
    st_ = s(tmp_path)
    state = {}
    deferred = [{"phase": "doctor_findings", "reason": "watch budget spent"}]
    sm = seams(watch=lambda s_, n: {"behind": {}, "deferred": deferred})
    out = levels.flow(st_, state, NOW, sm)
    assert out["skipped_watch"] == [
        {"step": "doctor_findings", "reason": "watch budget spent"}]
    rec = state["skipped_watch"]
    assert rec["streak"] == 1 and rec["rows"] == out["skipped_watch"]
    json.loads(json.dumps(rec))                          # JSON-clean

    out = levels.flow(st_, state, NOW, sm)               # still deferring: 2
    assert state["skipped_watch"]["streak"] == 2

    sm2 = seams(watch=lambda s_, n: {"behind": {}})      # a clean watch clears
    out = levels.flow(st_, state, NOW, sm2)
    assert "skipped_watch" not in out and "skipped_watch" not in state


def test_skipped_watch_survives_the_levels_json_round_trip(tmp_path):
    """_load carries the record forward so the streak and the stall check read
    the pass a reloaded state file last wrote."""
    path = tmp_path / "levels.json"
    rec = {"at": NOW.isoformat(), "streak": 4,
           "rows": [{"step": "dead_dispatches", "reason": "watch budget spent"}]}
    path.write_text(json.dumps({"skipped_watch": rec}), encoding="utf-8")
    assert levels._load(path)["skipped_watch"] == rec


def test_a_chronic_watch_deferral_is_a_stall_finding(tmp_path):
    """streak >= WATCH_SKIP_STREAK -> a doctor finding naming the phases the
    step's budget never reaches; below the streak the budget is just working."""
    st_ = SimpleNamespace(state_dir=tmp_path)
    rec = {"streak": 3, "at": NOW.isoformat(),
           "rows": [{"step": "doctor_findings", "reason": "watch budget spent"}]}
    (tmp_path / "levels.json").write_text(
        json.dumps({"skipped_watch": rec}), encoding="utf-8")
    lines = [line for ok, line in stall_checks.doctor_checks(st_) if not ok]
    assert any("watch: doctor_findings deferred 3 passes" in line
               for line in lines)
    rec["streak"] = 2
    (tmp_path / "levels.json").write_text(
        json.dumps({"skipped_watch": rec}), encoding="utf-8")
    assert not any("watch:" in line for ok, line in
                   stall_checks.doctor_checks(st_) if not ok)


def test_a_watch_over_budget_yields_its_phases_not_the_level(tmp_path):
    """The whole point: an over-budget watch returns a result with deferred
    phases and the pass completes - no hard stop, no lost level. The lane
    stays open on the fresh behind count the mandatory phases produced."""
    st_ = s(tmp_path, pulse_=config.Pulse(watch_budget_s=90))
    deferred = [{"phase": "stale_worktrees", "reason": "watch budget spent"}]
    sm = seams(watch=lambda s_, n: {"behind": {"origin": 0},
                                    "deferred": deferred})
    out = levels.flow(st_, {}, NOW, sm)
    assert "hard-stopped" not in json.dumps(out)
    assert out["skipped_watch"][0]["step"] == "stale_worktrees"
    assert "did not complete" not in out.get("skipped", "")  # watch returned


def test_a_hung_watch_is_cut_at_the_240s_step_bound(tmp_path):
    """A watch that ignores its cooperative budget (a phase that never
    returns) is still cut by the step bound - the old 240s
    FLOW_STEP_BUDGET_S bound kept as the floor - and the level completes
    with the honest skipped_tier2 row and a closed lane."""
    st_ = s(tmp_path, pulse_=config.Pulse(watch_budget_s=90, flow_slices="off"))
    timeouts = []

    def spawn(target):
        target()

        class W:
            def wait(self, t):
                timeouts.append(t)
                return False
        return W()

    sm = seams(spawn_step=spawn, watch=lambda s_, n: {"behind": {}})
    out = levels.flow(st_, {}, NOW, sm)
    # the wait is the 240s floor minus a few microseconds of elapsed wall clock (239.9999...), so an exact == is a flake on Linux
    assert timeouts[0] == pytest.approx(240.0, abs=1.0)
    skipped = {r["step"]: r["reason"] for r in out["skipped_tier2"]}
    assert skipped["watch"].startswith("over 240s")
    assert "did not complete" in out["skipped"]       # no behind count: closed


def test_a_stuck_tier1_step_still_dies_at_the_300s_level_stop(tmp_path, monkeypatch):
    """The safety property the budgets must not weaken (review should-fix #2):
    a step that never returns - the fake worker's wait() answers 'still
    running' to every probe - is still abandoned at flow's 300s
    level_hard_stop_s, and the level result names the tier-1 step it died
    in. The cooperative yields change nothing about this bound."""
    from agentflow_loop import tick
    st_ = s(tmp_path, pulse_=config.Pulse(levels=("flow",)))
    accounts_ok(st_)
    monkeypatch.setattr(tick, "budget_gates", lambda s_, now, fn: (True, True))
    monkeypatch.setattr(
        tick, "queue_maintenance",
        lambda *a, **k: {"blocked": [], "dispatched": [], "errors": [],
                         "held": [], "deferred_rows": [], "deferred": []})
    waits = []

    class Stuck:
        """spawn_level seam: runs the level inline (its journal still sees the
        step boundaries), then never reports done - 'the pass never returned'."""
        def __init__(self, target):
            target()

        def wait(self, timeout_s):
            waits.append(timeout_s)
            return False

    out = levels.run(st_, NOW, seams=seams(spawn_level=Stuck))
    # "collective publish" is the last boundary the pass's journal sees: since
    # the Flow_Budget_Squeeze directive (#1246) the level's final step notes
    # itself too, so a hang there is named instead of folded into "judgment"
    # (see test_each_formerly_folded_step_is_named_by_the_hard_stop).
    assert out["flow"] == {"error": "hard-stopped", "step": "collective publish"}
    assert waits == [300.0, 30.0]                    # stop, then the child-kill grace wait
    state = json.loads((st_.state_dir / "levels.json").read_text())
    assert state["hard_stops"]["flow"]["streak"] == 1
    assert state["hard_stops"]["flow"]["step"] == "collective publish"


# --- the queue lane's row budget ---------------------------------------------


def _maint_settings(tmp_path):
    from agentflow_loop.config import Limits
    sd = tmp_path / "state"
    return SimpleNamespace(
        name="t", workspace=tmp_path / "ws", state_dir=sd, protected=frozenset(),
        limits=Limits(max_concurrent_agents=5, max_wakes_per_day=2,
                      min_free_ram_gb=1),
        memory_triage=False, approvers=("robert",),
        inbox=sd / "inbox", processing=sd / "processing", done=sd / "done",
        outbox=sd / "outbox", state_file=sd / "state.json",
        lock_file=sd / "tick.lock", log_file=sd / "agentflow.log",
        reviews=sd / "reviews", digest=sd / "digest.md",
        backlog_policy=sd / "backlog_policy.yaml",
        backlog_state=sd / "backlog.json", decisions_file=sd / "decisions.json",
        decisions_sent=sd / "decisions.sent", alive_file=sd / "resident.alive",
        claude_cli="claude", pulse=config.Pulse(),
        dispatch_logs=sd / "dispatch_logs")


def _d(repo, name, label, branch="b", assigned="devin"):
    return SimpleNamespace(
        repo=repo, path=Path(f"C:/ws/{repo}/docs/directives/{name}"),
        queue_label=label, explicit_status=label, has_queue_block=True,
        branch=branch, base_branch="main", title=name,
        last_modified=NOW.timestamp(), assigned_to=assigned)


def _deps(directives):
    return SimpleNamespace(
        directives=lambda: directives, last_runs=lambda: {},
        pid_alive=lambda pid, s=None: False,
        set_status=lambda *a, **k: {}, redispatch=lambda repo, file: {},
        approve=lambda repo, file: {}, diagnose_run=lambda repo, file, path: None)


def test_a_spent_row_budget_defers_every_row_and_sweep(tmp_path):
    """budget_s=0: the pass yields before any row work, naming every row it
    owed in deferred_rows and every tail sweep in deferred - the loaded-box
    behaviour the directive asks for instead of a mid-list 300s stop."""
    st_ = _maint_settings(tmp_path)
    ds = [_d("R", "A.md", "Approved"), _d("R", "B.md", "Approved")]
    out = queue_steps.queue_maintenance(st_, _deps(ds), NOW, 0, budget_s=0)
    assert out["deferred_rows"] == ["R/A.md", "R/B.md"]
    # i > 0 guarantee (peer re-review N2): the first unit still runs under a
    # spent share so the ring advances; everything after it defers.
    assert set(out["deferred"]) == {
        "priority escalation sweep",
        "queue bookkeeping sweep", "fan-in pass", "smart-kill sweep",
        "janitor pass", "prewarm refresh"}
    assert out["dispatched"] == [] and out["errors"] == []


def _dispatching_deps(directives, clock, cost=100.0):
    """_deps whose redispatch spends `cost` seconds of the pass's clock per
    row - the clock only advances inside a row's own work, so no script of
    clock readings can drift out of sync with the loop (the review's
    fragile-clock nit)."""
    deps = _deps(directives)

    def redispatch(repo, file):
        clock.t += cost
        return {}

    deps.redispatch = redispatch
    return deps


def test_the_row_loop_yields_at_its_share_and_names_the_tail(tmp_path):
    """A share that covers part of the list processes the head and defers the
    rest - rows past the boundary are named, not silently dropped."""
    st_ = _maint_settings(tmp_path)
    ds = [_d("R", f"{c}.md", "Approved") for c in "ABC"]
    clock = _Clock()
    out = queue_steps.queue_maintenance(
        st_, _dispatching_deps(ds, clock), NOW, 0, budget_s=5, clock=clock)
    assert out["dispatched"] == ["R/A.md"]
    assert out["deferred_rows"] == ["R/B.md", "R/C.md"]
    assert "fan-in pass" in out["deferred"]


def test_deferred_rows_rotate_to_the_front_next_pass(tmp_path):
    """The review's BLOCKER: queue-cursor.json starts each pass after the last
    completed unit, so the tail the share could not reach goes FIRST next
    pass instead of starving under the head's re-sort - the ring wraps so a
    tight share rotates through rows and sweeps alike."""
    st_ = _maint_settings(tmp_path)
    ds = [_d("R", f"{c}.md", "Approved") for c in "ABC"]
    clock = _Clock()
    deps = _dispatching_deps(ds, clock)

    out1 = queue_steps.queue_maintenance(st_, deps, NOW, 0, budget_s=5,
                                         clock=clock)
    assert out1["dispatched"] == ["R/A.md"]
    assert out1["deferred_rows"] == ["R/B.md", "R/C.md"]

    clock.t = 0.0
    out2 = queue_steps.queue_maintenance(st_, deps, NOW, 0, budget_s=5,
                                         clock=clock)
    assert out2["dispatched"] == ["R/B.md"]          # the deferred head went first
    assert out2["deferred_rows"] == ["R/C.md", "R/A.md"]   # and the ring wrapped

    clock.t = 0.0
    out3 = queue_steps.queue_maintenance(st_, deps, NOW, 0, budget_s=5,
                                         clock=clock)
    assert out3["dispatched"] == ["R/C.md"]
    assert out3["deferred_rows"] == ["R/A.md", "R/B.md"]

    # The cursor file is the whole mechanism: corrupt-tolerant on the way in.
    (st_.state_dir / queue_steps.CURSOR_FILE).write_text("{corrupt")
    clock.t = 0.0
    out4 = queue_steps.queue_maintenance(st_, deps, NOW, 0, budget_s=5,
                                         clock=clock)
    assert out4["dispatched"] == ["R/A.md"]          # a lost cursor restarts at the head


def test_a_full_pass_clears_the_cursor_and_restarts_at_the_head(tmp_path):
    """Peer re-review N1: a pass that walks the WHOLE ring ends on the
    cursor unit itself - persisting it would pin every later pass to the
    same rotated start and invert priority/focus order for good. A
    completed pass clears the cursor, so the next pass starts at the
    head."""
    st_ = _maint_settings(tmp_path)
    ds = [_d("R", f"{c}.md", "Approved") for c in "ABC"]
    clock = _Clock()
    deps = _dispatching_deps(ds, clock)

    out1 = queue_steps.queue_maintenance(st_, deps, NOW, 0, budget_s=5,
                                         clock=clock)
    assert out1["dispatched"] == ["R/A.md"]          # yielded mid-ring

    clock.t = 0.0
    out2 = queue_steps.queue_maintenance(st_, deps, NOW, 0, budget_s=100000,
                                         clock=clock)
    assert out2["dispatched"] == ["R/B.md", "R/C.md", "R/A.md"]
    assert out2["deferred_rows"] == []
    assert not (st_.state_dir / queue_steps.CURSOR_FILE).exists()

    clock.t = 0.0
    out3 = queue_steps.queue_maintenance(st_, deps, NOW, 0, budget_s=5,
                                         clock=clock)
    assert out3["dispatched"] == ["R/A.md"]          # head order restored
    assert out3["deferred_rows"] == ["R/B.md", "R/C.md"]


def test_an_unbudgeted_pass_leaves_no_cursor(tmp_path):
    """budget_s=None is the tick's own lane: canonical order, every row
    reached - and no cursor file, so a later budgeted pass is never resumed
    from a point the unbudgeted lane cannot see."""
    st_ = _maint_settings(tmp_path)
    ds = [_d("R", "A.md", "Approved")]
    queue_steps.queue_maintenance(st_, _deps(ds), NOW, 0)
    assert not (st_.state_dir / queue_steps.CURSOR_FILE).exists()


def test_an_unbudgeted_maintenance_pass_finishes_everything(tmp_path):
    """budget_s=None keeps the pre-budget contract: every row is reached and
    no deferred rows exist - the pacing.py caller's path, unchanged."""
    st_ = _maint_settings(tmp_path)
    ds = [_d("R", "A.md", "Approved")]
    out = queue_steps.queue_maintenance(st_, _deps(ds), NOW, 0)
    assert out["deferred_rows"] == [] and out["deferred"] == []
    assert out["dispatched"] == ["R/A.md"]


def test_the_maintenance_share_comes_back_from_the_level_hard_stop(tmp_path):
    """_queue_maint_share: hard_stop minus elapsed minus the tail reserve -
    negative room means every row defers instead of eating the tail."""
    st_ = s(tmp_path)                                    # flow hard stop 300
    assert levels._queue_maint_share(st_, None, 0.0, lambda: 40.0) == 215.0
    assert levels._queue_maint_share(st_, None, 0.0, lambda: 290.0) == -35.0
    st_none = s(tmp_path, pulse_=config.Pulse(level_hard_stop_s={"flow": 0}))
    assert levels._queue_maint_share(st_none, None, 0.0, lambda: 0.0) is None


def test_deferred_maintenance_rows_land_in_levels_json(tmp_path, monkeypatch):
    """flow() records the lane's deferral on the state snapshot: a streaked
    levels.json row the stall check reads, cleared by a full pass."""
    from agentflow_loop import tick
    st_ = s(tmp_path)
    accounts_ok(st_)
    monkeypatch.setattr(tick, "budget_gates", lambda s_, now, fn: (True, True))
    monkeypatch.setattr(
        tick, "queue_maintenance",
        lambda *a, **k: {"blocked": [], "dispatched": [], "errors": [],
                         "held": [], "deferred_rows": ["R/B.md"],
                         "deferred": ["janitor pass"]})
    state = {}
    levels.flow(st_, state, NOW, seams())
    rec = state["maintenance_deferred"]
    assert rec["streak"] == 1 and rec["rows"] == ["R/B.md"]
    assert rec["sweeps"] == ["janitor pass"]

    monkeypatch.setattr(
        tick, "queue_maintenance",
        lambda *a, **k: {"blocked": [], "dispatched": [], "errors": [],
                         "held": [], "deferred_rows": [], "deferred": []})
    levels.flow(st_, state, NOW, seams())
    assert "maintenance_deferred" not in state


def test_a_chronic_maintenance_deferral_is_a_stall_finding(tmp_path):
    """The cursor ring rotates the owed work, so a streak no longer means the
    same tail starving - it means the share is chronically short, which the
    doctor still names."""
    st_ = SimpleNamespace(state_dir=tmp_path)
    rec = {"streak": 3, "at": NOW.isoformat(), "rows": ["R/B.md"],
           "sweeps": ["janitor pass"]}
    (tmp_path / "levels.json").write_text(
        json.dumps({"maintenance_deferred": rec}), encoding="utf-8")
    lines = [line for ok, line in stall_checks.doctor_checks(st_) if not ok]
    assert any("queue maintenance: R/B.md deferred 3 passes" in line
               for line in lines)


def test_a_deferral_streak_is_a_digest_line_too(tmp_path):
    """The directive names the digest (review should-fix #4): a deferral
    streak at the doctor's threshold also prints in hard_stop.digest_lines -
    the beat digest's loud row - not only in levels.json."""
    st_ = SimpleNamespace(state_dir=tmp_path)
    (tmp_path / "levels.json").write_text(json.dumps({
        "skipped_watch": {"streak": 3, "at": NOW.isoformat(),
                          "rows": [{"step": "doctor_findings",
                                    "reason": "watch budget spent"}]},
        "maintenance_deferred": {"streak": 3, "at": NOW.isoformat(),
                                 "rows": ["R/B.md"],
                                 "sweeps": ["janitor pass"]}}),
        encoding="utf-8")
    lines = hard_stop.digest_lines(st_)
    assert "watch deferred: doctor_findings x3" in lines
    assert "queue deferred: R/B.md, janitor pass x3" in lines
    # Below the streak a deferral is the budget working - no loud row.
    (tmp_path / "levels.json").write_text(json.dumps({
        "skipped_watch": {"streak": 1, "at": NOW.isoformat(), "rows": []},
        "maintenance_deferred": {"streak": 2, "at": NOW.isoformat(),
                                 "rows": [], "sweeps": []}}), encoding="utf-8")
    assert not any("deferred" in line for line in hard_stop.digest_lines(st_))
