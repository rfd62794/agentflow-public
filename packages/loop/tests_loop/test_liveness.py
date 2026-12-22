"""liveness.py: one resume-aware liveness verdict for tick, pulse and overseer.

Hermetic: devin_cli_mcp's RUNS_DIR/LOGS_DIR are repointed at tmp_path, so the
harness's real state dir is never read and a run record is just a JSON file.
"""

import os
from datetime import datetime

import pytest

from agentflow_loop import liveness

NOW = datetime(2026, 9, 23, 12, 0)


@pytest.fixture
def harness(tmp_path, monkeypatch):
    """devin_cli_mcp's state dirs pointed at tmp_path; returns tmp_path."""
    from devin_cli_mcp import config as devin_config
    monkeypatch.setattr(devin_config, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(devin_config, "LOGS_DIR", tmp_path / "logs")
    (tmp_path / "logs").mkdir()
    return tmp_path


def _record(tmp_path, **over):
    from devin_cli_mcp import runs as devin_runs
    fields = dict(
        session_id="s1", repo="R", directive="D.md", worktree=str(tmp_path),
        branch="b", model=None, pid=4321, started="2026-09-23T11:00:00",
        state="running", last_activity="2026-09-23T11:00:00")
    fields.update(over)
    record = devin_runs.RunRecord(**fields)
    devin_runs.save(record)
    return record


def _touch(path, when=NOW):
    os.utime(path, (when.timestamp(), when.timestamp()))


# --- the supervisor's record is the verdict ---------------------------------


def test_no_record_is_no_verdict(harness):
    """The caller's pid+log fallback only runs when the harness has nothing
    to say."""
    assert liveness.devin_record_verdict("R", "D.md") is None


def test_a_running_record_with_a_live_pid_is_alive(harness, tmp_path, monkeypatch):
    """`running` needs a live pid whose start matches the record's last write,
    or fresh logs - here the pid checks out, so the record owns the verdict."""
    from directive_queue_mcp import runner
    monkeypatch.setattr(runner, "pid_alive", lambda pid, proc_started=None: True)
    monkeypatch.setattr(runner, "_proc_started",
                        lambda pid: datetime(2026, 9, 23, 10, 59).timestamp())
    _record(tmp_path, state="running")
    owned, why = liveness.devin_record_verdict("R", "D.md")
    assert owned is True and "running" in why


def test_a_running_record_with_a_dead_pid_and_silent_logs_is_stale(
        harness, tmp_path, monkeypatch):
    """The 2026-10-10 shutdown shape: the watcher died with the OS so `running`
    was never flipped. Dead pid + silent logs = stale, and pulse reports it."""
    from directive_queue_mcp import runner
    monkeypatch.setattr(runner, "pid_alive", lambda pid, proc_started=None: False)
    _record(tmp_path, state="running")
    owned, note = liveness.devin_record_verdict("R", "D.md")
    assert owned is False and "supervisor record stale" in note


def test_a_recoverable_record_with_resumes_left_is_alive(harness, tmp_path):
    """stalled/refused/exited_unreported are the states watch.py hands to
    recover.attempt - while resumes remain, the supervisor still owns it."""
    _record(tmp_path, state="stalled", resumes=1)
    assert liveness.devin_record_verdict("R", "D.md")[0] is True


def test_work_uncommitted_is_still_recoverable(harness, tmp_path):
    """The tick's recoverable set included work_uncommitted; the shared verdict
    must not narrow it."""
    _record(tmp_path, state="work_uncommitted", resumes=0)
    assert liveness.devin_record_verdict("R", "D.md")[0] is True


def test_a_terminal_record_reports_its_own_note(harness, tmp_path):
    _record(tmp_path, state="failed_verification", note="check exited 1")
    owned, note = liveness.devin_record_verdict("R", "D.md")
    assert owned is False and note == "check exited 1"


def test_a_recoverable_record_past_the_resume_cap_is_terminal(harness, tmp_path):
    _record(tmp_path, state="refused", resumes=2)
    owned, note = liveness.devin_record_verdict("R", "D.md")
    assert owned is False and "refused" in note


def test_a_broken_records_dir_is_no_verdict(harness, tmp_path, monkeypatch):
    """Best-effort: an unreadable record reads as 'no record', never 'dead'."""
    from devin_cli_mcp import runs as devin_runs
    monkeypatch.setattr(devin_runs, "for_directive",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("nope")))
    assert liveness.devin_record_verdict("R", "D.md") is None


# --- the fallback: the dispatch log OR any resume log -------------------------


def test_the_recorded_dispatch_log_still_counts(harness, tmp_path):
    log = tmp_path / "dispatch.log"
    log.write_text("alive\n", encoding="utf-8")
    _touch(log)
    assert liveness.recently_active(str(log), "R", "D.md", NOW, 20) is True


def test_a_fresh_resume_log_counts_as_active(harness):
    """The Copier_Golden_Paths gap: recover.attempt writes
    <session>-resume<n>.log under LOGS_DIR, not the recorded dispatch log. The
    slug <repo>-<stem> covers a run whose record has not bound a session yet."""
    resume = harness / "logs" / "r-d-resume1.log"
    resume.write_text("resumed and working\n", encoding="utf-8")
    _touch(resume)
    assert liveness.recently_active(None, "R", "D.md", NOW, 20) is True


def test_a_resume_log_named_for_the_bound_session_counts(harness, tmp_path):
    """Once the record binds a real session id the resume logs carry it, not
    the slug."""
    _record(tmp_path)                                    # session_id "s1"
    resume = harness / "logs" / "s1-resume1.log"
    resume.write_text("resumed\n", encoding="utf-8")
    _touch(resume)
    stale = tmp_path / "dispatch.log"
    stale.write_text("quiet\n", encoding="utf-8")
    _touch(stale, datetime(2026, 9, 23, 8, 0))
    assert liveness.recently_active(str(stale), "R", "D.md", NOW, 20) is True


def test_a_stale_resume_log_does_not_count(harness):
    resume = harness / "logs" / "r-d-resume1.log"
    resume.write_text("went quiet\n", encoding="utf-8")
    _touch(resume, datetime(2026, 9, 23, 8, 0))
    assert liveness.recently_active(None, "R", "D.md", NOW, 20) is False


def test_another_directives_resume_log_does_not_count(harness):
    """Session ids are directive-scoped: a different directive's fresh resume
    log must not keep this run looking alive."""
    other = harness / "logs" / "r-other-resume1.log"
    other.write_text("x\n", encoding="utf-8")
    _touch(other)
    assert liveness.recently_active(None, "R", "D.md", NOW, 20) is False


def test_everything_silent_is_not_active(harness, tmp_path):
    old = tmp_path / "dispatch.log"
    old.write_text("x\n", encoding="utf-8")
    _touch(old, datetime(2026, 9, 23, 8, 0))
    assert liveness.recently_active(str(old), "R", "D.md", NOW, 20) is False


def test_no_log_and_no_harness_is_not_active(tmp_path, monkeypatch):
    """An install without devin_cli_mcp falls back to the dispatch log alone."""
    monkeypatch.setitem(__import__("sys").modules, "devin_cli_mcp", None)
    assert liveness.recently_active(None, "R", "D.md", NOW, 20) is False
