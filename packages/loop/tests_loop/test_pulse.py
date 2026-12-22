import os
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import pulse

REPO = Path("C:/Github/AgentFlow")


def s(tmp_path):
    sd = tmp_path / "state"
    return SimpleNamespace(workspace=tmp_path / "ws", state_dir=sd, log_file=sd / "agentflow.log")


class Notes:
    def __init__(self):
        self.lines = []
    def notify(self, text, *, urgent=False):
        self.lines.append(text)
        return "sent"


def d(repo, name, label="In progress"):
    return SimpleNamespace(repo=repo, path=Path(f"ws/{repo}/docs/directives/{name}"), queue_label=label)


def fake_git(remotes=("origin",), behind=None, fail_fetch=(), fail_remote=False):
    """subprocess.run stand-in for `git -C <repo> ...`: remotes, per-remote fetch failure,
    and ahead/behind counts from the `behind` map (mutate it between pulses)."""
    behind = behind if behind is not None else {}
    def run(cmd, **kw):
        args = cmd[3:]
        if fail_remote:
            return SimpleNamespace(returncode=1, stdout="")
        if args[0] == "remote":
            return SimpleNamespace(returncode=0, stdout="\n".join(remotes) + "\n")
        if args[0] == "fetch":
            return SimpleNamespace(returncode=1 if args[1] in fail_fetch else 0, stdout="")
        if args[0] == "rev-list":
            remote = args[-1].split("...")[1].split("/")[0]
            ahead, back = behind.get(remote, (0, 0))
            return SimpleNamespace(returncode=0, stdout=f"{ahead}\t{back}\n")
        return SimpleNamespace(returncode=0, stdout="")
    return run


class _PopenFake:
    """A subprocess.Popen stand-in around the old synchronous subprocess.run
    fake: communicate() is when the canned result materializes."""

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
    def factory(cmd, **kw):
        return _PopenFake(run, cmd, kw)
    return factory


def run_pulse(st, notes, *, scan=None, last_runs=None, pid_alive=None):
    return pulse.run(st, notifier=notes, repo=REPO,
                     scan=scan or (lambda ws: []),
                     last_runs=last_runs or (lambda: {}),
                     pid_alive=pid_alive or (lambda pid, proc_started=None: False))


def test_a_failed_fetch_reports_unknown_and_does_not_raise(tmp_path, monkeypatch):
    st, notes = s(tmp_path), Notes()
    monkeypatch.setattr(pulse.subprocess, "Popen",
                        popen_fake(fake_git(remotes=("origin", "upstream"),
                                            fail_fetch=("upstream",))))
    out = run_pulse(st, notes)
    assert out["behind"] == {"origin": 0} and out["unknown"] == ["upstream"]
    assert notes.lines == []


def test_behind_origin_notifies_once_and_names_the_count(tmp_path, monkeypatch):
    st, notes = s(tmp_path), Notes()
    monkeypatch.setattr(pulse.subprocess, "Popen", popen_fake(fake_git(behind={"origin": (0, 3)})))
    out = run_pulse(st, notes)
    assert out["notified"] is True
    assert len(notes.lines) == 1 and "behind origin/main" in notes.lines[0] and "3" in notes.lines[0]


def test_a_dead_dispatch_is_named_and_the_queue_is_not_touched(tmp_path, monkeypatch):
    # A real directive file scanned by the real scanner: a queue write would change it.
    directives = tmp_path / "ws" / "R" / "docs" / "directives"
    directives.mkdir(parents=True)
    (tmp_path / "ws" / "R" / ".git").mkdir()
    f = directives / "Dead.md"
    f.write_text("# Dead\n\n<!-- queue:start -->\n| Field | Value |\n|---|---|\n"
                 "| Status | In progress |\n| Assigned to | devin |\n<!-- queue:end -->\n",
                 encoding="utf-8")
    before = f.read_bytes()

    from directive_queue_mcp import scanner
    _devin_store(tmp_path, monkeypatch)   # Assigned-to-devin now consults the harness
    st, notes = s(tmp_path), Notes()
    monkeypatch.setattr(pulse.subprocess, "Popen", popen_fake(fake_git()))
    out = run_pulse(st, notes, scan=scanner.scan_workspace,
                    last_runs=lambda: {("r", "dead.md"): {"pid": 4242}})
    assert out["notified"] is True and out["dead"] == ["R/Dead.md"]
    assert "R/Dead.md" in notes.lines[0]
    assert f.read_bytes() == before


def test_a_clean_pulse_says_nothing(tmp_path, monkeypatch):
    st, notes = s(tmp_path), Notes()
    monkeypatch.setattr(pulse.subprocess, "Popen", popen_fake(fake_git(behind={"origin": (0, 0)})))
    out = run_pulse(st, notes, scan=lambda ws: [d("R", "Live.md")],
                    last_runs=lambda: {("r", "live.md"): {"pid": 1, "proc_started": 100.0}},
                    pid_alive=lambda pid, proc_started=None: True)
    assert out["notified"] is False and notes.lines == []


def test_one_message_per_pulse_no_matter_how_much_is_wrong(tmp_path, monkeypatch):
    st, notes = s(tmp_path), Notes()
    monkeypatch.setattr(pulse.subprocess, "Popen", popen_fake(fake_git(behind={"origin": (0, 2)})))
    run_pulse(st, notes, scan=lambda ws: [d("R", "Dead.md")],
              last_runs=lambda: {("r", "dead.md"): {"pid": 9}})
    assert len(notes.lines) == 1 and "R/Dead.md" in notes.lines[0] and "2" in notes.lines[0]


def test_a_dead_dispatch_is_announced_once_per_run(tmp_path, monkeypatch):
    st, notes = s(tmp_path), Notes()
    rec = {"pid": 4242}
    monkeypatch.setattr(pulse.subprocess, "Popen", popen_fake(fake_git()))
    scan = lambda ws: [d("R", "Dead.md")]
    runs = lambda: {("r", "dead.md"): rec}
    run_pulse(st, notes, scan=scan, last_runs=runs)
    run_pulse(st, notes, scan=scan, last_runs=runs)   # same dead record: no nagging
    assert len(notes.lines) == 1
    rec["pid"] = 5150                                 # a NEW dispatch dying is new information
    run_pulse(st, notes, scan=scan, last_runs=runs)
    assert len(notes.lines) == 2 and "5150" in notes.lines[1]


def test_a_behind_count_is_reported_when_it_changes_not_every_pulse(tmp_path, monkeypatch):
    st, notes = s(tmp_path), Notes()
    counts = {"origin": (0, 2)}
    monkeypatch.setattr(pulse.subprocess, "Popen", popen_fake(fake_git(behind=counts)))
    run_pulse(st, notes)
    run_pulse(st, notes)                              # unchanged: silent
    assert len(notes.lines) == 1
    counts["origin"] = (0, 5)                         # grew: report again
    run_pulse(st, notes)
    counts["origin"] = (0, 1)                         # shrank: report again
    run_pulse(st, notes)
    counts["origin"] = (0, 0)                         # back to even: report once more
    run_pulse(st, notes)
    run_pulse(st, notes)                              # still even: silent
    assert len(notes.lines) == 4
    assert "5" in notes.lines[1] and "1" in notes.lines[2] and "even" in notes.lines[3]


# --- a peer's announced main beats the local count ----------------------------------
#
# The 2026-09-23 false red: the Tower counted itself 24 behind off a stale mirror.
# When peer-events.jsonl carries a main_advanced whose sha this repo does not even
# hold, the count is judging a stale fetch - name the peer's sha instead.


def fake_git_with_objects(behind, held=()):
    """fake_git plus a cat-file answer: shas in `held` are objects this repo has."""
    inner = fake_git(behind=behind)
    def run(cmd, **kw):
        args = cmd[3:]
        if args[0] == "cat-file":
            return SimpleNamespace(returncode=0 if args[2].split("^")[0] in held else 128,
                                   stdout="")
        return inner(cmd, **kw)
    return run


def peer_main(st, sha, remote="origin"):
    from agentflow_loop import peer_events
    peer_events.record(st.state_dir, {"kind": "main_advanced", "install": "tower-b",
                                      "repo": "AgentFlow", "remote": remote, "sha": sha})


def test_a_peers_announced_main_reports_the_sha_not_the_stale_count(tmp_path, monkeypatch):
    st, notes = s(tmp_path), Notes()
    peer_main(st, "f" * 40, remote="upstream")
    monkeypatch.setattr(pulse.subprocess, "Popen",
                        popen_fake(fake_git_with_objects({"origin": (0, 24)})))
    monkeypatch.setattr(pulse.checks, "queue_divergence", lambda repo: [])
    out = run_pulse(st, notes)
    assert out["notified"] is True
    line = ("AgentFlow: main is behind upstream/main - peer tower-b is at "
            f"{'f' * 12}, fetch upstream")
    assert out["peer_ahead"] == [line]
    assert len(notes.lines) == 1 and line in notes.lines[0]
    assert "24" not in notes.lines[0]                   # the stale count is not reported
    assert "is behind upstream" in notes.lines[0]       # behind-only: fyi/alert class kept
    run_pulse(st, notes)                                # same event: no nagging
    assert len(notes.lines) == 1


def test_a_newer_peer_sha_reports_again_and_a_held_one_hands_back_to_the_count(
        tmp_path, monkeypatch):
    st, notes = s(tmp_path), Notes()
    held = set()
    peer_main(st, "a" * 40)
    monkeypatch.setattr(pulse.subprocess, "Popen",
                        popen_fake(fake_git_with_objects({"origin": (0, 3)}, held)))
    monkeypatch.setattr(pulse.checks, "queue_divergence", lambda repo: [])
    run_pulse(st, notes)
    assert len(notes.lines) == 1 and "aaaaaaaaaaaa" in notes.lines[0]
    peer_main(st, "b" * 40)
    run_pulse(st, notes)                                # a new sha is a new report
    assert len(notes.lines) == 2 and "bbbbbbbbbbbb" in notes.lines[1]
    held.add("b" * 40)                                  # fetched: the count is honest again
    out = run_pulse(st, notes)
    assert "peer_ahead" not in out
    assert len(notes.lines) == 3 and "3 behind origin/main" in notes.lines[2]


def test_a_peer_sha_the_repo_already_holds_changes_nothing(tmp_path, monkeypatch):
    st, notes = s(tmp_path), Notes()
    peer_main(st, "c" * 40)
    monkeypatch.setattr(pulse.subprocess, "Popen",
                        popen_fake(fake_git_with_objects({"origin": (0, 2)}, {"c" * 40})))
    monkeypatch.setattr(pulse.checks, "queue_divergence", lambda repo: [])
    out = run_pulse(st, notes)
    assert "peer_ahead" not in out
    assert len(notes.lines) == 1 and "2 behind origin/main" in notes.lines[0]


def test_a_broken_peer_events_check_costs_the_pulse_nothing(tmp_path, monkeypatch):
    st, notes = s(tmp_path), Notes()
    monkeypatch.setattr(pulse.peer_events, "ahead_lines",
                        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("bad log")))
    monkeypatch.setattr(pulse.subprocess, "Popen", popen_fake(fake_git(behind={"origin": (0, 3)})))
    out = run_pulse(st, notes)
    assert len(notes.lines) == 1 and "3" in notes.lines[0] and "peer_ahead" not in out


# --- devin-assigned dispatches: the supervisor's record is the verdict --------


def _devin_store(tmp_path, monkeypatch):
    """The harness's state dirs pointed at tmp_path, so records and resume logs
    are faked files and nothing reads the install's real Devin state."""
    from devin_cli_mcp import config as devin_config
    monkeypatch.setattr(devin_config, "RUNS_DIR", tmp_path / "devin-runs")
    monkeypatch.setattr(devin_config, "LOGS_DIR", tmp_path / "devin-logs")


def _devin_record(tmp_path, name="Dead.md", **over):
    from devin_cli_mcp import runs as devin_runs
    fields = dict(
        session_id="s1", repo="R", directive=name, worktree=str(tmp_path),
        branch="b", model=None, pid=4321, started="2026-09-23T11:00:00",
        state="running", last_activity="2026-09-23T11:00:00")
    fields.update(over)
    devin_runs.save(devin_runs.RunRecord(**fields))


def test_a_devin_run_the_supervisor_owns_is_not_dead(tmp_path, monkeypatch):
    """A record that says running AND whose pid is live with a matching start
    time is a run the supervisor still owns - `running` alone no longer is."""
    from directive_queue_mcp import runner
    monkeypatch.setattr(runner, "pid_alive", lambda pid, proc_started=None: True)
    monkeypatch.setattr(runner, "_proc_started",
                        lambda pid: datetime(2026, 9, 23, 11, 0).timestamp())
    _devin_store(tmp_path, monkeypatch)
    _devin_record(tmp_path, state="running")
    st, notes = s(tmp_path), Notes()
    monkeypatch.setattr(pulse.subprocess, "Popen", popen_fake(fake_git()))
    directive = d("R", "Dead.md")
    directive.assigned_to = "devin"
    out = run_pulse(st, notes, scan=lambda ws: [directive],
                    last_runs=lambda: {("r", "dead.md"): {"pid": 4242}})
    assert out["dead"] == [] and notes.lines == []


def test_a_devin_run_with_a_terminal_record_is_dead(tmp_path, monkeypatch):
    """A terminal record reports its own note as the reason, so the pulse line
    carries the diagnosis instead of a bare 'pid is gone'."""
    _devin_store(tmp_path, monkeypatch)
    _devin_record(tmp_path, state="refused", resumes=2,
                  note="resume cap reached: a tool call was rejected")
    st, notes = s(tmp_path), Notes()
    monkeypatch.setattr(pulse.subprocess, "Popen", popen_fake(fake_git()))
    directive = d("R", "Dead.md")
    directive.assigned_to = "devin"
    out = run_pulse(st, notes, scan=lambda ws: [directive],
                    last_runs=lambda: {("r", "dead.md"): {"pid": 4242}})
    assert out["dead"] == ["R/Dead.md"]
    assert "resume cap reached" in notes.lines[0]


def test_a_devin_run_with_a_fresh_resume_log_is_not_dead(tmp_path, monkeypatch):
    """No readable record, recorded pid dead, dispatch log silent - but the
    resume log is being written, so the run is alive."""
    _devin_store(tmp_path, monkeypatch)
    logs = tmp_path / "devin-logs"
    logs.mkdir()
    resume = logs / "r-dead-resume1.log"
    resume.write_text("resumed and working\n", encoding="utf-8")
    st, notes = s(tmp_path), Notes()
    monkeypatch.setattr(pulse.subprocess, "Popen", popen_fake(fake_git()))
    directive = d("R", "Dead.md")
    directive.assigned_to = "devin"
    silent = tmp_path / "dispatch.log"
    silent.write_text("quiet\n", encoding="utf-8")
    old = datetime(2020, 1, 1).timestamp()
    os.utime(silent, (old, old))
    out = run_pulse(st, notes, scan=lambda ws: [directive],
                    last_runs=lambda: {("r", "dead.md"): {"pid": 4242, "log": str(silent)}})
    assert out["dead"] == [] and notes.lines == []


def test_a_devin_run_with_no_record_and_silent_logs_is_dead(tmp_path, monkeypatch):
    _devin_store(tmp_path, monkeypatch)
    (tmp_path / "devin-logs").mkdir()
    st, notes = s(tmp_path), Notes()
    monkeypatch.setattr(pulse.subprocess, "Popen", popen_fake(fake_git()))
    directive = d("R", "Dead.md")
    directive.assigned_to = "devin"
    out = run_pulse(st, notes, scan=lambda ws: [directive],
                    last_runs=lambda: {("r", "dead.md"): {"pid": 4242}})
    assert out["dead"] == ["R/Dead.md"]


def test_a_live_opencode_run_ignores_an_older_terminal_devin_record(tmp_path, monkeypatch):
    """The row stays devin-assigned; the beat applies a death policy to whatever
    this list names, so a live opencode run must not be on it."""
    _devin_store(tmp_path, monkeypatch)
    _devin_record(tmp_path, state="refused", resumes=2, note="resume cap reached")
    st, notes = s(tmp_path), Notes()
    monkeypatch.setattr(pulse.subprocess, "Popen", popen_fake(fake_git()))
    directive = d("R", "Dead.md")
    directive.assigned_to = "devin"
    out = run_pulse(st, notes, scan=lambda ws: [directive],
                    last_runs=lambda: {("r", "dead.md"): {
                        "pid": 4242, "proc_started": 1.0, "agent": "opencode"}},
                    pid_alive=lambda pid, proc_started=None: True)
    assert out["dead"] == [] and notes.lines == []


def test_dead_dispatches_flags_a_record_without_proc_started(tmp_path, monkeypatch):
    """The ghost-5252 shape: a pre-start-time record whose pid is now a live,
    unrelated process. No proc_started means the pid proves nothing - the run
    reads dead even though a bare pid check would call it alive."""
    _devin_store(tmp_path, monkeypatch)
    (tmp_path / "devin-logs").mkdir()
    st, notes = s(tmp_path), Notes()
    monkeypatch.setattr(pulse.subprocess, "Popen", popen_fake(fake_git()))
    directive = d("R", "Dead.md")
    directive.assigned_to = "devin"
    out = run_pulse(st, notes, scan=lambda ws: [directive],
                    last_runs=lambda: {("r", "dead.md"): {"pid": 5252}},
                    pid_alive=lambda pid, proc_started=None: True)
    assert out["dead"] == ["R/Dead.md"]


def test_install_task_pulse_is_a_one_minute_doctor_gated_task(tmp_path, monkeypatch):
    from agentflow_loop import doctor, install_task
    monkeypatch.setattr(doctor, "checks", lambda st: [(True, "ok")])
    ran = {}
    def fake_run(cmd, **kw):
        ran["cmd"] = cmd
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")
    monkeypatch.setattr(install_task.subprocess, "run", fake_run)
    assert install_task.main(SimpleNamespace(tick_minutes=30), "pulse") == 0
    cmd = ran["cmd"][-1]
    assert "AgentFlow Pulse" in cmd and "af_direct.py" in cmd and "pulse" in cmd
    assert "Minutes 1" in cmd and "RepetitionInterval" in cmd


def test_install_task_pulse_stops_when_doctor_fails(tmp_path, monkeypatch):
    from agentflow_loop import doctor, install_task
    monkeypatch.setattr(doctor, "checks", lambda st: [(False, "account claude: mismatch")])
    called = []
    monkeypatch.setattr(install_task.subprocess, "run", lambda *a, **k: called.append(a))
    assert install_task.main(SimpleNamespace(tick_minutes=30), "pulse") == 1
    assert called == []


# --- WP0: the pulse's own phases are journaled, so a hard stop names the guilty
# phase instead of just "watch" ------------------------------------------------


class _FakeClock:
    def __init__(self, t=0.0):
        self.t = t
    def __call__(self):
        return self.t


class _HungWorker:
    """run_level's spawn seam: run the target inline (the journal sees its
    note_step calls), then report wait() -> False - 'the level never returned'
    without a real hang."""
    def __init__(self, target):
        target()
    def wait(self, timeout_s):
        return False


def test_a_pulse_hard_stop_names_the_internal_phase_not_watch(tmp_path, monkeypatch):
    """A stall inside doctor_findings leaves the journal at 'doctor_findings' -
    the whole point of the per-phase note_step calls."""
    from agentflow_loop import hard_stop
    st, notes = s(tmp_path), Notes()
    monkeypatch.setattr(pulse.subprocess, "Popen", popen_fake(fake_git()))

    def hang(settings, **_kw):
        raise KeyboardInterrupt("wedged on a fetch")

    monkeypatch.setattr(pulse.checks, "doctor_findings", hang)
    out = hard_stop.run_level(
        lambda: run_pulse(st, notes), timeout_s=300, spawn=_HungWorker)
    assert out.timed_out and out.step == "doctor_findings"


def test_pulse_phases_each_lands_in_the_journal(tmp_path, monkeypatch):
    from agentflow_loop import hard_stop
    st, notes = s(tmp_path), Notes()
    monkeypatch.setattr(pulse.subprocess, "Popen", popen_fake(fake_git()))
    out = hard_stop.run_level(
        lambda: run_pulse(st, notes), timeout_s=0, spawn=_HungWorker)
    named = [step for step, _dur in out.steps]
    for phase in ("behind", "peer_events", "dead_dispatches",
                  "doctor_findings", "stale_worktrees", "notify", "summary"):
        assert phase in named


def test_a_slow_phase_shows_up_in_the_slowest_steps(tmp_path, monkeypatch):
    """Durations land beside the names: a 400s doctor_findings is the row the
    slowest-steps line prints."""
    from agentflow_loop import hard_stop
    st, notes = s(tmp_path), Notes()
    clock = _FakeClock()
    monkeypatch.setattr(pulse.subprocess, "Popen", popen_fake(fake_git()))
    real = pulse.checks.doctor_findings

    def slow(settings, **kw):
        clock.t += 400.0
        return real(settings, **kw)

    monkeypatch.setattr(pulse.checks, "doctor_findings", slow)
    out = hard_stop.run_level(
        lambda: run_pulse(st, notes), timeout_s=0, clock=clock, spawn=_HungWorker)
    assert dict(out.steps)["doctor_findings"] == 400.0


# --- WP4: decisions_pass names its own sub-phases ------------------------------


def test_decisions_pass_names_its_sub_phases(tmp_path):
    from agentflow_loop import hard_stop
    from agentflow_loop.pulse_steps import decisions as pulse_decisions
    deps = SimpleNamespace(directives=lambda: [], unmet=lambda *a, **k: [],
                           branch_tip_ts=lambda *a, **k: None)
    st = SimpleNamespace(decisions_file=tmp_path / "d.json",
                         decisions_sent=tmp_path / "sent",
                         state_dir=tmp_path)
    out = hard_stop.run_level(
        lambda: pulse_decisions.decisions_pass(st, deps, None,
                                               lambda *a, **k: "sent"),
        timeout_s=0, spawn=_HungWorker)
    named = [step for step, _dur in out.steps]
    assert "decisions: scan" in named and "decisions: pending" in named


def test_pulse_fetch_bounds_ssh_but_never_over_the_users_own(monkeypatch):
    """PR #1069 review: the bound must not overwrite a user's GIT_SSH_COMMAND."""
    import subprocess

    from agentflow_loop import hard_stop, repo_env
    seen = []
    monkeypatch.setattr(hard_stop, "run_process",
                        lambda argv, **kw: seen.append((argv, kw["env"]))
                        or subprocess.CompletedProcess(argv, 0, "", ""))
    monkeypatch.setattr(repo_env, "_config_ssh", lambda repo, env: False)
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    monkeypatch.delenv("GIT_SSH", raising=False)
    pulse._git(REPO, "fetch", "origin")
    assert seen[-1][1]["GIT_SSH_COMMAND"] == repo_env.BOUNDED_SSH
    pulse._git(REPO, "rev-parse", "HEAD")
    assert "GIT_SSH_COMMAND" not in seen[-1][1]
    monkeypatch.setenv("GIT_SSH_COMMAND", "ssh -i ~/.ssh/mine")
    pulse._git(REPO, "fetch", "origin")
    assert seen[-1][1]["GIT_SSH_COMMAND"] == "ssh -i ~/.ssh/mine"
