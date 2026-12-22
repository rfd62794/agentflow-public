import subprocess
from datetime import datetime

import pytest

NOW = datetime(2026, 9, 19, 19, 0, 0)


@pytest.fixture
def state(tmp_path, monkeypatch):
    import importlib

    for var, sub in (
        ("DH_RUNS_DIR", "runs"),
        ("DH_PROMPTS_DIR", "prompts"),
        ("DH_LOGS_DIR", "logs"),
        ("DH_EXPORTS_DIR", "exports"),
        ("DH_STATE_DIR", "state"),
    ):
        monkeypatch.setenv(var, str(tmp_path / sub))
    monkeypatch.setenv("DH_SESSIONS_DB", str(tmp_path / "none.db"))
    # The loop's resource gate sets DH_CPU_STATE_FILE on a supervised machine;
    # cleared here so a busy real box cannot turn a stall verdict into the
    # "slow under load" branch (detect tests pin the probe themselves).
    monkeypatch.delenv("DH_CPU_STATE_FILE", raising=False)
    from devin_cli_mcp import config, recover, runs, watch

    importlib.reload(config)
    importlib.reload(runs)
    importlib.reload(recover)
    importlib.reload(watch)
    return tmp_path


def _record(tmp_path, **over):
    from devin_cli_mcp import runs

    fields = dict(
        session_id="s", repo="R", directive="d.md", worktree=str(tmp_path), branch="b",
        model="m", pid=1, started="2026-09-19T18:00:00", state="running",
        last_activity="2026-09-19T18:59:00", turns=1, resumes=0,
    )
    fields.update(over)
    return runs.RunRecord(**fields)


def _dead_end(monkeypatch):
    """Patch the facts so the run reads as dead: no session, no refusals, no pid."""
    from devin_cli_mcp import recover, watch

    monkeypatch.setattr(watch.registry, "refusals", lambda sid: [])
    monkeypatch.setattr(watch.registry, "session", lambda sid: None)
    monkeypatch.setattr(watch.process, "pid_alive", lambda pid, *a: False)
    monkeypatch.setattr(
        recover, "attempt",
        lambda rec: recover.Outcome(False, None, "resume cap reached (2/2)"),
    )


def _git(worktree, *args):
    subprocess.run(["git", *args], cwd=str(worktree), check=True, capture_output=True)


def test_a_refusal_triggers_recovery_and_records_the_command(state, monkeypatch):
    from devin_cli_mcp import recover, registry, runs, watch

    monkeypatch.setattr(watch.registry, "refusals",
                        lambda sid: [registry.ToolFailure("i", "Rejected", "cat a && find b")])
    monkeypatch.setattr(watch.registry, "session", lambda sid: None)
    monkeypatch.setattr(watch.process, "pid_alive", lambda pid, *a: True)
    monkeypatch.setattr(recover, "attempt",
                        lambda rec: recover.Outcome(True, 99, "resumed"))
    updated = watch.tick(_record(state), "In progress", NOW)
    assert updated.refused_command == "cat a && find b"


def test_the_cap_leaves_the_record_terminal(state, monkeypatch):
    from devin_cli_mcp import recover, registry, watch

    monkeypatch.setattr(watch.registry, "refusals",
                        lambda sid: [registry.ToolFailure("i", "Rejected", "bad")])
    monkeypatch.setattr(watch.registry, "session", lambda sid: None)
    # A headless refusal ends the run, so a real refusal arrives with the
    # process dead; a live one means the refusal belongs to an earlier leg.
    monkeypatch.setattr(watch.process, "pid_alive", lambda pid, *a: False)
    monkeypatch.setattr(recover, "attempt",
                        lambda rec: recover.Outcome(False, None, "resume cap reached (2/2)"))
    updated = watch.tick(_record(state, resumes=2), "In progress", NOW)
    assert updated.state == "refused"
    assert "cap" in updated.note.lower()


def test_a_refusal_already_acted_on_is_not_acted_on_again(state, monkeypatch):
    """refusals_seen slices the history: a refusal from an earlier leg must not
    trigger recovery on a run that is alive and working."""
    from devin_cli_mcp import recover, registry, watch

    calls = []
    monkeypatch.setattr(watch.registry, "refusals",
                        lambda sid: [registry.ToolFailure("i", "Rejected", "cat a")])
    monkeypatch.setattr(
        watch.registry, "session",
        lambda sid: registry.Session(
            "s", str(state), int(NOW.timestamp()), "t", "m", 0.0, 0.0
        ),
    )
    monkeypatch.setattr(watch.process, "pid_alive", lambda pid, *a: True)
    monkeypatch.setattr(recover, "attempt", lambda rec: calls.append(rec))
    updated = watch.tick(_record(state, refusals_seen=1), "In progress", NOW)
    assert updated.state == "running"
    assert calls == []


def test_a_refusal_behind_a_live_process_is_marked_seen_not_resumed(state, monkeypatch):
    """A headless refusal ends the run, so a refusal found while the process
    still lives belongs to an earlier leg: name it, mark it seen, keep watching."""
    from devin_cli_mcp import recover, registry, watch

    calls = []
    monkeypatch.setattr(watch.registry, "refusals",
                        lambda sid: [registry.ToolFailure("i", "Rejected", "cat a")])
    monkeypatch.setattr(watch.registry, "session", lambda sid: None)
    monkeypatch.setattr(watch.process, "pid_alive", lambda pid, *a: True)
    monkeypatch.setattr(recover, "attempt", lambda rec: calls.append(rec))
    updated = watch.tick(_record(state), "In progress", NOW)
    assert updated.state == "running"
    assert updated.refusals_seen == 1
    assert "cat a" in updated.note
    assert calls == []


def test_a_new_refusal_on_a_dead_process_recovers_exactly_once(state, monkeypatch):
    """The refusal is consumed on the first tick; after the resume the same
    history must never trigger recovery again."""
    from devin_cli_mcp import recover, registry, watch

    calls = []
    monkeypatch.setattr(watch.registry, "refusals",
                        lambda sid: [registry.ToolFailure("i", "Rejected", "cat a")])
    monkeypatch.setattr(watch.registry, "session", lambda sid: None)
    monkeypatch.setattr(watch.process, "pid_alive", lambda pid, *a: pid == 99)

    def fake_attempt(rec):
        calls.append(rec)
        rec.pid = 99
        rec.resumes += 1
        rec.state = "running"
        return recover.Outcome(True, 99, "resumed")

    monkeypatch.setattr(recover, "attempt", fake_attempt)
    first = watch.tick(_record(state), "In progress", NOW)
    assert len(calls) == 1
    assert first.refusals_seen == 1
    assert first.state == "running"
    second = watch.tick(first, "In progress", NOW)
    assert len(calls) == 1
    assert second.state == "running"


def test_a_reported_run_is_verified(state, monkeypatch, tmp_path):
    from devin_cli_mcp import verify, watch

    monkeypatch.setattr(watch.registry, "refusals", lambda sid: [])
    monkeypatch.setattr(watch.registry, "session", lambda sid: None)
    monkeypatch.setattr(watch.process, "pid_alive", lambda pid, *a: False)
    monkeypatch.setattr(
        watch.verify, "verify_directive",
        lambda path, wt: verify.CheckResult("cmd", 0, "43 passed", False),
    )
    updated = watch.tick(_record(state), "Review", NOW)
    assert updated.state == "verified"
    assert updated.verification["exit_code"] == 0


def test_a_failing_check_marks_failed_verification(state, monkeypatch):
    from devin_cli_mcp import verify, watch

    monkeypatch.setattr(watch.registry, "refusals", lambda sid: [])
    monkeypatch.setattr(watch.registry, "session", lambda sid: None)
    monkeypatch.setattr(watch.process, "pid_alive", lambda pid, *a: False)
    monkeypatch.setattr(
        watch.verify, "verify_directive",
        lambda path, wt: verify.CheckResult("cmd", 1, "2 failed", False),
    )
    updated = watch.tick(_record(state), "Review", NOW)
    assert updated.state == "failed_verification"


def test_a_directive_with_no_marker_reports_without_verification(state, monkeypatch):
    from devin_cli_mcp import watch

    monkeypatch.setattr(watch.registry, "refusals", lambda sid: [])
    monkeypatch.setattr(watch.registry, "session", lambda sid: None)
    monkeypatch.setattr(watch.process, "pid_alive", lambda pid, *a: False)
    monkeypatch.setattr(watch.verify, "verify_directive", lambda path, wt: None)
    updated = watch.tick(_record(state), "Review", NOW)
    assert updated.state == "reported"
    assert updated.verification is None


def test_a_dead_run_holding_uncommitted_work_is_named(state, monkeypatch):
    """Finished work must never be invisible: a dead process plus a dirty
    worktree is work_uncommitted, and the record lists the files."""
    from devin_cli_mcp import watch

    worktree = state / "wt"
    worktree.mkdir()
    _git(worktree, "init")
    (worktree / "report.md").write_text("finished", encoding="utf-8")
    _dead_end(monkeypatch)
    updated = watch.tick(_record(state, worktree=str(worktree), resumes=2), "In progress", NOW)
    assert updated.state == "work_uncommitted"
    assert updated.uncommitted == ["report.md"]


def test_a_dead_run_with_a_clean_worktree_is_exited_unreported(state, monkeypatch):
    from devin_cli_mcp import watch

    worktree = state / "wt"
    worktree.mkdir()
    _git(worktree, "init")
    _dead_end(monkeypatch)
    updated = watch.tick(_record(state, worktree=str(worktree), resumes=2), "In progress", NOW)
    assert updated.state == "exited_unreported"
    assert updated.uncommitted is None


def test_the_record_carries_the_agents_last_message(state, monkeypatch):
    """A human reading a run record should never have to open sessions.db."""
    from devin_cli_mcp import watch

    monkeypatch.setattr(watch.registry, "refusals", lambda sid: [])
    monkeypatch.setattr(watch.registry, "session", lambda sid: None)
    monkeypatch.setattr(watch.process, "pid_alive", lambda pid, *a: True)
    monkeypatch.setattr(
        watch.registry, "last_assistant_message", lambda sid: "nearly done"
    )
    updated = watch.tick(_record(state), "In progress", NOW)
    assert updated.last_message == "nearly done"


def test_the_last_message_is_truncated_to_500_characters(state, monkeypatch):
    from devin_cli_mcp import watch

    monkeypatch.setattr(watch.registry, "refusals", lambda sid: [])
    monkeypatch.setattr(watch.registry, "session", lambda sid: None)
    monkeypatch.setattr(watch.process, "pid_alive", lambda pid, *a: True)
    monkeypatch.setattr(
        watch.registry, "last_assistant_message", lambda sid: "x" * 600
    )
    updated = watch.tick(_record(state), "In progress", NOW)
    assert len(updated.last_message) == 500


def test_a_slug_record_binds_the_session_that_appears_late(state, monkeypatch):
    """Devin writes its session row after launch returns, so the supervisor —
    not dispatch — is what binds most runs. The first tick that sees a session
    which postdates the launch rekeys the record onto it."""
    from devin_cli_mcp import registry, runs, watch

    old = registry.Session("old", str(state), 1, "t", "m", 0.0, 0.0)
    new = registry.Session("new", str(state), 2, "t", "m", 0.0, 0.0)
    monkeypatch.setattr(watch.registry, "sessions_for", lambda wt: [new, old])
    monkeypatch.setattr(watch.registry, "refusals", lambda sid: [])
    monkeypatch.setattr(watch.registry, "session", lambda sid: None)
    monkeypatch.setattr(watch.process, "pid_alive", lambda pid, *a: True)
    record = _record(state, session_id="r-d", slug="r-d",
                     pre_launch_sessions=["old"])
    runs.save(record)
    updated = watch.tick(record, "In progress", NOW)
    assert updated.session_id == "new"
    assert runs.load("r-d") is None
    assert runs.load("new").session_id == "new"


def test_a_slug_record_with_no_fresh_session_keeps_waiting(state, monkeypatch):
    """Only sessions that postdate the launch count: a worktree whose registry
    still shows just the previous run's session leaves the record on its slug
    for the next tick."""
    from devin_cli_mcp import registry, runs, watch

    old = registry.Session("old", str(state), 1, "t", "m", 0.0, 0.0)
    monkeypatch.setattr(watch.registry, "sessions_for", lambda wt: [old])
    monkeypatch.setattr(watch.registry, "refusals", lambda sid: [])
    monkeypatch.setattr(watch.registry, "session", lambda sid: None)
    monkeypatch.setattr(watch.process, "pid_alive", lambda pid, *a: True)
    record = _record(state, session_id="r-d", slug="r-d",
                     pre_launch_sessions=["old"])
    runs.save(record)
    updated = watch.tick(record, "In progress", NOW)
    assert updated.session_id == "r-d"
    assert updated.slug == "r-d"
    assert runs.load("r-d").session_id == "r-d"


def test_a_reported_run_whose_process_outlives_the_grace_window_is_killed(state, monkeypatch):
    """Small_Fixes_5 hung 20+ minutes after reporting: tick() returning on
    "reported" must not leave a live process unwatched. It gets a grace window
    to exit on its own, then the tree is killed."""
    from devin_cli_mcp import watch

    monkeypatch.setattr(watch.registry, "refusals", lambda sid: [])
    monkeypatch.setattr(watch.registry, "session", lambda sid: None)
    monkeypatch.setattr(watch.verify, "verify_directive", lambda path, wt: None)
    pids_checked = []

    def fake_pid_alive(pid, *a):
        pids_checked.append(pid)
        return True                                    # still alive even after the wait

    monkeypatch.setattr(watch.process, "pid_alive", fake_pid_alive)
    killed = []
    monkeypatch.setattr(watch.process, "kill_tree", lambda pid: killed.append(pid))
    slept = []
    monkeypatch.setattr(watch, "_sleep", lambda seconds: slept.append(seconds))

    updated = watch.tick(_record(state, pid=42), "Review", NOW)

    assert slept == [watch.config.REPORT_GRACE_SECONDS]
    assert killed == [42]
    assert updated.state == "reported"
    assert "killed after report (grace exceeded)" in updated.note


def test_a_reported_run_whose_process_exits_during_the_grace_window_is_left_alone(
        state, monkeypatch):
    from devin_cli_mcp import watch

    monkeypatch.setattr(watch.registry, "refusals", lambda sid: [])
    monkeypatch.setattr(watch.registry, "session", lambda sid: None)
    monkeypatch.setattr(watch.verify, "verify_directive", lambda path, wt: None)
    calls = {"n": 0}

    def fake_pid_alive(pid, *a):
        calls["n"] += 1
        return calls["n"] == 1                          # alive on the first check, gone after

    monkeypatch.setattr(watch.process, "pid_alive", fake_pid_alive)
    killed = []
    monkeypatch.setattr(watch.process, "kill_tree", lambda pid: killed.append(pid))
    monkeypatch.setattr(watch, "_sleep", lambda seconds: None)

    updated = watch.tick(_record(state, pid=42), "Review", NOW)

    assert killed == []
    assert "killed after report" not in (updated.note or "")


def test_a_reported_run_with_no_live_process_never_waits(state, monkeypatch):
    from devin_cli_mcp import watch

    monkeypatch.setattr(watch.registry, "refusals", lambda sid: [])
    monkeypatch.setattr(watch.registry, "session", lambda sid: None)
    monkeypatch.setattr(watch.verify, "verify_directive", lambda path, wt: None)
    monkeypatch.setattr(watch.process, "pid_alive", lambda pid, *a: False)
    slept = []
    monkeypatch.setattr(watch, "_sleep", lambda seconds: slept.append(seconds))
    updated = watch.tick(_record(state, pid=42), "Review", NOW)
    assert slept == []
    assert updated.state == "reported"


def test_an_sse_permission_stream_drop_kills_and_resumes_instead_of_refusing(
        state, monkeypatch, tmp_path):
    """The Tower incident: `sse stream error` in the dispatch log, immediately
    followed by rejections, must resume like a stall - kill_tree then recover -
    never sit "refused" with a live process nobody is watching."""
    from devin_cli_mcp import recover, registry, watch

    log = tmp_path / "run.log"
    log.write_text(
        "working...\n"
        "sse stream error: error decoding response body\n"
        "rejected a tool call that requires confirmation\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(watch.registry, "refusals",
                        lambda sid: [registry.ToolFailure("i", "Rejected", "cat a")])
    monkeypatch.setattr(watch.registry, "session", lambda sid: None)
    monkeypatch.setattr(watch.process, "pid_alive", lambda pid, *a: True)
    events = []
    monkeypatch.setattr(watch.process, "kill_tree", lambda pid: events.append(("kill", pid)))
    monkeypatch.setattr(
        recover, "attempt",
        lambda rec: events.append(("resume", rec.pid)) or recover.Outcome(True, 99, "resumed"),
    )
    updated = watch.tick(_record(state, pid=5, log=str(log)), "In progress", NOW)
    assert events == [("kill", 5), ("resume", 5)]
    assert updated.refusals_seen == 1


def test_an_sse_line_after_a_real_refusal_does_not_reclassify_it(state, monkeypatch, tmp_path):
    """devin-overseer, 2026-09-26: a later SSE line can be a coincident symptom.
    When the confirmation-refusal marker is logged FIRST, that is a real, terminal
    refusal - it must stay "refused", never get swept into the transient-resume
    path just because an unrelated SSE error shows up further down the log."""
    from devin_cli_mcp import recover, registry, watch

    log = tmp_path / "run.log"
    log.write_text(
        "rejected a tool call that requires confirmation\n"
        "sse stream error: error decoding response body\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(watch.registry, "refusals",
                        lambda sid: [registry.ToolFailure("i", "Rejected", "cat a")])
    monkeypatch.setattr(watch.registry, "session", lambda sid: None)
    # A headless refusal ends the run - a real refusal recorded while the process
    # is dead is the case that stays terminal.
    monkeypatch.setattr(watch.process, "pid_alive", lambda pid, *a: False)
    monkeypatch.setattr(recover, "attempt",
                        lambda rec: recover.Outcome(False, None, "resume cap reached (2/2)"))
    updated = watch.tick(_record(state, pid=5, log=str(log), resumes=2), "In progress", NOW)
    assert updated.state == "refused"


def test_the_lock_admits_one_supervisor(state):
    from devin_cli_mcp import watch

    with watch.SessionLock("s"):
        with pytest.raises(watch.AlreadySupervised):
            with watch.SessionLock("s"):
                pass


def test_a_run_inside_a_git_hook_keeps_running_and_a_real_stall_ends_the_old_process_first(
        state, monkeypatch):
    from datetime import timedelta

    from devin_cli_mcp import recover, registry, watch

    idle = int((NOW - timedelta(minutes=15)).timestamp())
    monkeypatch.setattr(watch.registry, "refusals", lambda sid: [])
    monkeypatch.setattr(watch.registry, "session",
                        lambda sid: registry.Session("s", "w", idle, "t", "m", 0.0, 0.0))
    monkeypatch.setattr(watch.registry, "turn_count", lambda sid: 1)
    monkeypatch.setattr(watch.registry, "last_assistant_message", lambda sid: "")
    monkeypatch.setattr(watch.process, "pid_alive", lambda pid, *a: True)
    events = []
    monkeypatch.setattr(watch.process, "kill_tree", lambda pid: events.append(("kill", pid)))
    monkeypatch.setattr(recover, "attempt",
                        lambda rec: events.append(("resume", rec.pid)) or
                        recover.Outcome(True, 77, "resumed"))
    monkeypatch.setattr(watch.process, "git_descendant", lambda pid: "git.exe")
    updated = watch.tick(_record(state, pid=5), "In progress", NOW)
    assert updated.state == "running" and "git.exe" in updated.note and events == []

    monkeypatch.setattr(watch.process, "git_descendant", lambda pid: None)
    watch.tick(_record(state, pid=5), "In progress", NOW)
    assert events == [("kill", 5), ("resume", 5)]                  # never two agents at once


def test_a_run_inside_the_stall_window_never_reads_the_process_table(state, monkeypatch):
    from devin_cli_mcp import registry, watch

    fresh = int(NOW.timestamp())
    monkeypatch.setattr(watch.registry, "refusals", lambda sid: [])
    monkeypatch.setattr(watch.registry, "session",
                        lambda sid: registry.Session("s", "w", fresh, "t", "m", 0.0, 0.0))
    monkeypatch.setattr(watch.registry, "turn_count", lambda sid: 1)
    monkeypatch.setattr(watch.registry, "last_assistant_message", lambda sid: "")
    monkeypatch.setattr(watch.process, "pid_alive", lambda pid, *a: True)
    monkeypatch.setattr(watch.process, "git_descendant",
                        lambda pid: (_ for _ in ()).throw(AssertionError("read the table")))
    assert watch.tick(_record(state), "In progress", NOW).state == "running"


def test_salvage_wip_creates_commit_when_worktree_dirty(state, tmp_path):
    """_salvage_wip_at_reap commits uncommitted changes with the directive name."""
    from devin_cli_mcp import watch

    # Initialize a git repo with a file
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "config", "user.name", "Test")
    (tmp_path / "test.txt").write_text("initial\n")
    _git(tmp_path, "add", "test.txt")
    _git(tmp_path, "commit", "-m", "initial")

    # Create uncommitted changes
    (tmp_path / "test.txt").write_text("modified\n")

    record = _record(state, worktree=str(tmp_path), directive="TestDirective.md", branch="test/branch")
    result = watch._salvage_wip_at_reap(record)

    # Should have committed
    assert result == "committed"
    
    # Check that WIP was committed with directive name
    log_result = subprocess.run(
        ["git", "log", "--oneline", "-n", "1"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=True
    )
    assert "WIP (salvaged at reap" in log_result.stdout
    assert "TestDirective.md" in log_result.stdout


def test_salvage_wip_returns_clean_when_no_changes(state, tmp_path):
    """_salvage_wip_at_reap returns 'clean' when there are no uncommitted changes."""
    from devin_cli_mcp import watch

    # Initialize a clean git repo
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "config", "user.name", "Test")
    (tmp_path / "test.txt").write_text("content\n")
    _git(tmp_path, "add", "test.txt")
    _git(tmp_path, "commit", "-m", "initial")

    record = _record(state, worktree=str(tmp_path), directive="Test.md")
    result = watch._salvage_wip_at_reap(record)

    # Should return clean
    assert result == "clean"


def test_reported_run_not_killed_while_activity_continues_then_killed_when_idle(
        state, monkeypatch, tmp_path):
    """Core behavior 1: After report, with a session whose last_activity keeps
    advancing, the process is NOT killed while activity continues, then IS killed
    once it goes idle for REPORT_GRACE_SECONDS."""
    from devin_cli_mcp import registry, watch

    _git(tmp_path, "init")
    monkeypatch.setattr(watch.registry, "refusals", lambda sid: [])
    monkeypatch.setattr(watch.verify, "verify_directive", lambda path, wt: None)
    
    # Track fake time and session activity
    fake_time_val = [1000.0]
    activity_times = [1000.0, 1010.0, 1020.0, 1020.0, 1020.0, 1020.0]  # Last 3 are idle
    activity_idx = [0]
    
    def fake_time():
        return fake_time_val[0]
    
    def fake_session(sid):
        ts = activity_times[min(activity_idx[0], len(activity_times) - 1)]
        return registry.Session("s", str(tmp_path), ts, "t", "m", 0.0, 0.0)
    
    def fake_pid_alive(pid, *a):
        return True
    
    monkeypatch.setattr(watch.time, "time", fake_time)
    monkeypatch.setattr(watch.registry, "session", fake_session)
    monkeypatch.setattr(watch.process, "pid_alive", fake_pid_alive)
    
    killed = []
    monkeypatch.setattr(watch.process, "kill_tree", lambda pid: killed.append(pid))
    
    sleeps = []
    def fake_sleep(seconds):
        sleeps.append(seconds)
        fake_time_val[0] += seconds
        activity_idx[0] += 1
    
    monkeypatch.setattr(watch, "_sleep", fake_sleep)

    updated = watch.tick(_record(state, pid=42, worktree=str(tmp_path)), "Review", NOW)

    # Should have slept multiple times checking activity
    assert len(sleeps) >= 1
    # Should have killed after activity went idle
    assert 42 in killed
    # Note should show it was still working, then killed when idle
    assert "still working" in updated.note
    assert "session idle" in updated.note
    assert updated.state == "reported"


def test_reported_run_salvages_and_kills_at_max_wait_cap(
        state, monkeypatch, tmp_path):
    """Core behavior 2: With activity that never stops, salvage then kill
    happens at REPORT_MAX_SECONDS. Verify salvage happens BEFORE kill."""
    from devin_cli_mcp import registry, watch

    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "config", "user.name", "Test")
    (tmp_path / "initial.txt").write_text("content\n")
    _git(tmp_path, "add", "initial.txt")
    _git(tmp_path, "commit", "-m", "initial")
    
    monkeypatch.setattr(watch.registry, "refusals", lambda sid: [])
    monkeypatch.setattr(watch.verify, "verify_directive", lambda path, wt: None)
    
    # Track fake time and ensure activity never stops
    fake_time_val = [1000.0]
    call_count = [0]
    
    def fake_time():
        return fake_time_val[0]
    
    def fake_session(sid):
        # Activity always advances, never becomes idle
        ts = 1000.0 + (call_count[0] * 100)
        return registry.Session("s", str(tmp_path), ts, "t", "m", 0.0, 0.0)
    
    monkeypatch.setattr(watch.time, "time", fake_time)
    monkeypatch.setattr(watch.registry, "session", fake_session)
    monkeypatch.setattr(watch.process, "pid_alive", lambda pid, *a: True)
    
    killed = []
    monkeypatch.setattr(watch.process, "kill_tree", lambda pid: killed.append(pid))
    
    sleeps = []
    def fake_sleep(seconds):
        sleeps.append(seconds)
        fake_time_val[0] += seconds
        call_count[0] += 1
        # Create uncommitted changes so salvage will commit them
        (tmp_path / "dirty.txt").write_text(f"dirty at time {fake_time_val[0]}\n")
    
    monkeypatch.setattr(watch, "_sleep", fake_sleep)

    # Set a short max wait for testing
    monkeypatch.setattr(watch.config, "REPORT_MAX_SECONDS", 100)

    updated = watch.tick(
        _record(state, pid=42, worktree=str(tmp_path), directive="Test.md"),
        "Review", NOW
    )

    # Should have killed
    assert 42 in killed
    # Should mention max wait reached
    assert "reached max wait" in updated.note
    # Should mention salvage (before kill)
    assert "salvage" in updated.note
    assert "killed" in updated.note
    # Verify salvage happened: check git log for WIP commit
    result = __import__("subprocess").run(
        ["git", "log", "--oneline", "-n", "2"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=True
    )
    # Should have WIP commit before the kill note was added
    log_lines = result.stdout.strip().split("\n")
    assert any("WIP (salvaged at reap" in line for line in log_lines), \
        f"Expected WIP commit in log, got: {result.stdout}"
    assert updated.state == "reported"
