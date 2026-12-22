"""dead_agents.sweep: seam-faked passes - fake pids, fake decisions, never a
real process and never the real state_dir beyond tmp_path."""

import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import dead_agents, kill
from tests_loop.test_kill import settings as kill_settings, sweep_seams

NOW = datetime(2026, 10, 1, 15, 0, 0)


def settings(tmp_path):
    return SimpleNamespace(state_dir=tmp_path / "sd", workspace=tmp_path / "ws")


def run(repo="AgentFlow", file="X_Directive.md", pid=1234, **kw):
    return {"repo": repo, "file": file, "pid": pid,
            "started": (NOW - timedelta(hours=2)).isoformat(), **kw}


def seams(tmp_path, *, records=(), record_alive=lambda r: False,
          pid_alive=lambda pid, proc_started=None: False, directives=None,
          decisions=(), stale=None, prune_out=None, killed=None):
    def _kill_one(dec):
        if killed is not None:
            killed.append(dec)
        return f"{dec.run.get('repo')}/{dec.run.get('file')}", None, False
    return SimpleNamespace(
        run_records=lambda: list(records),
        directive=lambda repo, file: (directives or {}).get((repo, file)),
        pid_alive=pid_alive,
        record_alive=record_alive,
        evaluate=lambda recs: list(decisions),
        kill_one=_kill_one,
        leases_path=lambda: tmp_path / "agent-leases.json",
        leases_stale=lambda p: stale or {"pending": 0, "leases": 0},
        leases_prune=lambda p: prune_out or {"dropped_pending": 0, "dropped_leases": 0},
        log=lambda line: None,
    )


def d(status="Review", branch=None):
    return SimpleNamespace(queue_label=status, branch=branch)


def audit(tmp_path):
    log = tmp_path / "sd" / dead_agents.AUDIT_NAME
    return ([json.loads(l) for l in log.read_text(encoding="utf-8").splitlines() if l.strip()]
            if log.is_file() else [])


# --- detection ------------------------------------------------------------------


def test_dead_pid_on_an_in_progress_row_is_reported_never_killed(tmp_path):
    st = settings(tmp_path)
    killed = []
    sm = seams(tmp_path, records=[run()], directives={("AgentFlow", "X_Directive.md"): d("In progress")},
               killed=killed)
    out = dead_agents.sweep(st, apply=True, now=NOW, seams=sm)
    assert len(out["dead_in_progress"]) == 1
    assert "beat's death policy" in out["dead_in_progress"][0]
    assert killed == [] and out["killed"] == []


def test_dead_pid_on_a_finished_row_is_normal_history_not_a_dead_agent(tmp_path):
    st = settings(tmp_path)
    sm = seams(tmp_path, records=[run()],
               directives={("AgentFlow", "X_Directive.md"): d("Done")})
    out = dead_agents.sweep(st, now=NOW, seams=sm)
    assert out["dead_in_progress"] == [] and out["ghosts"] == []


def test_a_reused_pid_is_a_ghost_report_never_a_kill_target(tmp_path):
    """pid number alive but record_alive False - that process is somebody
    else's now; killing it would be a guess."""
    st = settings(tmp_path)
    killed = []
    sm = seams(tmp_path, records=[run()],
               record_alive=lambda r: False,
               pid_alive=lambda pid, proc_started=None: True,
               directives={("AgentFlow", "X_Directive.md"): d("Done")},
               killed=killed)
    out = dead_agents.sweep(st, apply=True, now=NOW, seams=sm)
    assert len(out["ghosts"]) == 1 and "not the recorded run" in out["ghosts"][0]
    assert killed == []


def test_redispatched_row_is_not_reported_dead_for_its_old_pid(tmp_path):
    """The 8880-vs-27760 shape: a re-dispatch appends a second record; the
    newest is live, so the row is never named dead for the superseded pid."""
    st = settings(tmp_path)
    old = run(pid=8880, started=(NOW - timedelta(hours=6)).isoformat())
    new = run(pid=27760, started=(NOW - timedelta(hours=1)).isoformat())
    sm = seams(tmp_path, records=[old, new],
               record_alive=lambda r: r["pid"] == 27760,
               directives={("AgentFlow", "X_Directive.md"): d("In progress")})
    out = dead_agents.sweep(st, now=NOW, seams=sm)
    assert out["dead_in_progress"] == [] and out["ghosts"] == []
    assert out["superseded"] == 1


def test_newest_record_dead_and_row_in_progress_is_still_reported(tmp_path):
    """Newest-wins drops older lines, not the verdict on the current one: a
    genuinely dead newest record on an In-progress row is still named."""
    st = settings(tmp_path)
    old = run(pid=8880, started=(NOW - timedelta(hours=6)).isoformat())
    new = run(pid=27760, started=(NOW - timedelta(hours=1)).isoformat())
    sm = seams(tmp_path, records=[old, new],
               directives={("AgentFlow", "X_Directive.md"): d("In progress")})
    out = dead_agents.sweep(st, now=NOW, seams=sm)
    assert len(out["dead_in_progress"]) == 1
    assert "pid 27760" in out["dead_in_progress"][0]
    assert out["superseded"] == 1


# --- orphan kills (tier A only) ---------------------------------------------------


def test_tier_a_orphan_is_killed_only_with_apply(tmp_path):
    st = settings(tmp_path)
    killed = []
    dec = kill.Decision("A", run(), kill=True, branch="directive/x",
                        evidence="directive is Review; pid 1234 still alive")
    sm = seams(tmp_path, records=[run()], record_alive=lambda r: True,
               decisions=[dec], killed=killed)
    report = dead_agents.sweep(st, now=NOW, seams=sm)
    assert len(report["orphans"]) == 1 and report["killed"] == [] and killed == []
    applied = dead_agents.sweep(st, apply=True, now=NOW, seams=sm)
    assert len(applied["killed"]) == 1 and killed == [dec]


def test_tiers_b_c_d_are_reported_never_killed(tmp_path):
    """Stalled-live, ambiguous and pressure kills stay under [kill] config -
    the dead-agents sweep only ends work already proven over."""
    st = settings(tmp_path)
    killed = []
    decs = [kill.Decision("B", run(file="Stalled.md"), kill=True,
                          evidence="quiet log, no commits, quiet worktree"),
            kill.Decision("C", run(file="Ambiguous.md"), escalate=True,
                          evidence="some stall legs hold"),
            kill.Decision("D", run(file="Triaged.md"), kill=True,
                          evidence="over cap"),
            kill.Decision("ok", run(file="Healthy.md"))]
    sm = seams(tmp_path, records=[run()], record_alive=lambda r: True,
               decisions=decs, killed=killed)
    out = dead_agents.sweep(st, apply=True, now=NOW, seams=sm)
    assert len(out["stalled_or_pressure"]) == 3 and out["live_ok"] == 1
    assert killed == [] and out["killed"] == []


def test_a_kill_failure_is_an_error_not_a_crash(tmp_path):
    st = settings(tmp_path)
    dec = kill.Decision("A", run(), kill=True, evidence="orphan")
    sm = seams(tmp_path, records=[run()], record_alive=lambda r: True,
               decisions=[dec], killed=[])
    sm.kill_one = lambda d: (_ for _ in ()).throw(RuntimeError("terminate blew up"))
    out = dead_agents.sweep(st, apply=True, now=NOW, seams=sm)
    assert out["killed"] == [] and len(out["errors"]) == 1
    assert "terminate blew up" in out["errors"][0]


def test_apply_reads_the_answer_the_real_kill_one_gives(tmp_path):
    """The kill_one seam wired to kill._kill_one itself, over fake kill seams:
    a hand-written fake can drift from the real return shape, this cannot."""
    st = kill_settings(tmp_path)
    dec = kill.Decision("A", run(), kill=True, evidence="orphan")
    up = {1234}
    kseams = sweep_seams([run()], pid_alive=lambda pid, proc_started=None: pid in up)
    kseams.terminate = lambda pid: up.discard(pid) or True
    sm = seams(tmp_path, records=[run()], record_alive=lambda r: True,
               decisions=[dec])
    sm.kill_one = lambda d: kill._kill_one(st, d, NOW, kseams, None, kill._kill_cfg(st))
    out = dead_agents.sweep(st, apply=True, now=NOW, seams=sm)
    assert out["errors"] == []
    assert out["killed"] == ["AgentFlow/X_Directive.md"]


def test_a_reaped_worktree_is_named_on_the_killed_line(tmp_path):
    st = settings(tmp_path)
    dec = kill.Decision("A", run(), kill=True, evidence="orphan")
    sm = seams(tmp_path, records=[run()], record_alive=lambda r: True,
               decisions=[dec])
    sm.kill_one = lambda d: ("AgentFlow/X_Directive.md", "removed", False)
    out = dead_agents.sweep(st, apply=True, now=NOW, seams=sm)
    assert out["killed"] == ["AgentFlow/X_Directive.md; worktree removed"]


def test_a_held_force_kill_is_reported_never_counted_as_killed(tmp_path):
    """_kill_one holsters the force kill while the autosave is only a local
    commit - the process may well still be running."""
    st = settings(tmp_path)
    dec = kill.Decision("A", run(), kill=True, evidence="orphan")
    sm = seams(tmp_path, records=[run()], record_alive=lambda r: True,
               decisions=[dec])
    sm.kill_one = lambda d: ("AgentFlow/X_Directive.md", None, True)
    out = dead_agents.sweep(st, apply=True, now=NOW, seams=sm)
    assert out["killed"] == [] and out["errors"] == []
    assert len(out["stalled_or_pressure"]) == 1
    assert "force kill held" in out["stalled_or_pressure"][0]


# --- leases ----------------------------------------------------------------------


def test_stale_leases_are_counted_and_pruned_only_with_apply(tmp_path):
    st = settings(tmp_path)
    sm = seams(tmp_path, stale={"pending": 2, "leases": 3},
               prune_out={"dropped_pending": 2, "dropped_leases": 3})
    report = dead_agents.sweep(st, now=NOW, seams=sm)
    assert report["stale_leases"] == 3 and report["stale_pending"] == 2
    assert report["leases_dropped"] == 0
    applied = dead_agents.sweep(st, apply=True, now=NOW, seams=sm)
    assert applied["leases_dropped"] == 3 and applied["pending_dropped"] == 2


def test_employee_leases_are_counted_and_pruned_but_live_employees_never_are(tmp_path):
    from datetime import timezone
    from agentflow_loop import employees
    st = settings(tmp_path)
    now = datetime.now(timezone.utc)
    employees.write_record(
        st.state_dir, kind="devin", pid=111, console="old", lanes=["queue"],
        model="m", proc_started=1.0,
        now=now - timedelta(seconds=employees.STALE_AFTER_S + 60))
    live_path = employees.write_record(
        st.state_dir, kind="claude", pid=222, console="live", lanes=["queue"],
        model="m", proc_started=2.0, now=now)
    sm = seams(tmp_path, pid_alive=lambda pid, proc_started=None: pid == 222)
    report = dead_agents.sweep(st, now=now, seams=sm)
    assert report["stale_employees"] == 1 and report["employees_dropped"] == 0
    applied = dead_agents.sweep(st, apply=True, now=now, seams=sm)
    assert applied["employees_dropped"] == 1
    assert live_path.exists()
    assert [e.pid for e in employees.list_records(st.state_dir)] == [222]


# --- bookkeeping ------------------------------------------------------------------


def test_unreadable_run_records_is_an_error_not_a_crash(tmp_path):
    st = settings(tmp_path)
    sm = seams(tmp_path)
    sm.run_records = lambda: (_ for _ in ()).throw(OSError("locked"))
    out = dead_agents.sweep(st, now=NOW, seams=sm)
    assert out["errors"] == ["run records unreadable: locked"]


def test_every_pass_appends_one_audit_line(tmp_path):
    st = settings(tmp_path)
    sm = seams(tmp_path, records=[run()],
               directives={("AgentFlow", "X_Directive.md"): d("In progress")})
    dead_agents.sweep(st, now=NOW, seams=sm)
    dead_agents.sweep(st, apply=True, now=NOW, seams=sm)
    recs = audit(tmp_path)
    assert len(recs) == 2
    assert recs[0]["applied"] is False and recs[1]["applied"] is True
    assert recs[0]["dead_in_progress"] == 1
    assert recs[0]["source"] == "manual"


def test_sweep_audit_false_writes_no_audit_line(tmp_path):
    """health's pass is a pure read: audit=False skips _audit entirely, so
    dead-agents.jsonl is never even created; the default still appends."""
    st = settings(tmp_path)
    sm = seams(tmp_path, records=[run()],
               directives={("AgentFlow", "X_Directive.md"): d("In progress")})
    dead_agents.sweep(st, now=NOW, seams=sm, audit=False)
    assert audit(tmp_path) == []
    dead_agents.sweep(st, now=NOW, seams=sm)
    assert len(audit(tmp_path)) == 1


# --- --if-older-than: the beat skips a fresh sweep ----------------------------


def cli_state(tmp_path, monkeypatch):
    """A real config.load() into tmp dirs - the beat-report CLI test's TOML."""
    cfg = tmp_path / "agentflow.toml"
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg.write_text(f"""
[install]
name = "t"
workspace = "{ws.as_posix()}"
state_dir = "{(tmp_path / 'sd').as_posix()}"
[approvers]
humans = ["robert"]
[accounts.claude]
auth_method = "claude.ai"
org_id = "o"
[accounts.devin]
team_id = "d"
""", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    return tmp_path / "sd"


def fake_sweep(calls):
    def _fake(*a, **kw):
        calls.append(kw)
        return {"dead_in_progress": [], "ghosts": [], "orphans": [], "killed": [],
                "stale_leases": 0, "leases_dropped": 0, "live_ok": 0,
                "stalled_or_pressure": [], "errors": [], "superseded": 0}
    return _fake


def test_if_older_than_skips_a_fresh_sweep_and_writes_nothing(tmp_path, monkeypatch,
                                                            capsys):
    sd = cli_state(tmp_path, monkeypatch)
    sd.mkdir(parents=True)
    ts = (datetime.now() - timedelta(minutes=2)).isoformat(timespec="seconds")
    (sd / dead_agents.AUDIT_NAME).write_text(
        json.dumps({"ts": ts, "applied": False}) + "\n", encoding="utf-8")
    calls = []
    monkeypatch.setattr(dead_agents, "sweep", fake_sweep(calls))
    from agentflow_loop import cli
    assert cli.main(["dead-agents", "--if-older-than", "30"]) == 0
    assert calls == []                              # skipped: no sweep ran
    assert "skipped, last sweep 2m ago" in capsys.readouterr().out
    assert len(audit(tmp_path)) == 1                # and no audit line written


def test_if_older_than_sweeps_when_stale_and_tags_source_beat(tmp_path, monkeypatch,
                                                            capsys):
    sd = cli_state(tmp_path, monkeypatch)
    sd.mkdir(parents=True)
    ts = (datetime.now() - timedelta(hours=1)).isoformat(timespec="seconds")
    (sd / dead_agents.AUDIT_NAME).write_text(
        json.dumps({"ts": ts, "applied": False}) + "\n", encoding="utf-8")
    calls = []
    monkeypatch.setattr(dead_agents, "sweep", fake_sweep(calls))
    from agentflow_loop import cli
    assert cli.main(["dead-agents", "--if-older-than", "30"]) == 0
    assert calls == [{"apply": False, "source": "beat"}]
    assert "dead-agents: 0 dead In-progress" in capsys.readouterr().out
    assert cli.main(["dead-agents"]) == 0
    assert calls[-1] == {"apply": False, "source": "manual"}
