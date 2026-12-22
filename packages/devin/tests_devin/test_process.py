import os
import subprocess
import sys

from devin_cli_mcp import process


def test_the_current_process_is_alive():
    assert process.pid_alive(os.getpid()) is True


def test_an_exited_process_is_not_alive():
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    assert process.pid_alive(child.pid) is False


def test_an_impossible_pid_is_not_alive():
    assert process.pid_alive(999999999) is False


def test_a_matching_start_time_keeps_the_pid_alive(monkeypatch):
    monkeypatch.setattr(process, "process_started", lambda pid: 100.0)
    assert process.pid_alive(os.getpid(), 100.0) is True
    assert process.pid_alive(os.getpid(), 100.0 + 4.9) is True     # within 5 s


def test_a_recycled_pid_is_not_alive(monkeypatch):
    # The live process's creation time differs from the record's by over 5 s:
    # the pid lives but the recorded process is gone.
    monkeypatch.setattr(process, "process_started", lambda pid: 999.0)
    assert process.pid_alive(os.getpid(), 100.0) is False


def test_an_unreadable_start_time_is_not_alive(monkeypatch):
    monkeypatch.setattr(process, "process_started", lambda pid: None)
    assert process.pid_alive(os.getpid(), 100.0) is False


def test_process_started_reads_a_live_process():
    started = process.process_started(os.getpid())
    if os.name == "nt":
        assert started is not None and started > 0
    else:
        assert started is None                       # Windows-only helper


def test_kill_tree_never_runs_for_a_nonpositive_pid(monkeypatch):
    """The only caller hands over the pid the harness recorded; a missing one
    must not reach taskkill at all."""
    calls = []
    monkeypatch.setattr(process.subprocess, "run", lambda *a, **k: calls.append(a))
    assert process.kill_tree(0) is False
    assert process.kill_tree(-5) is False
    assert calls == []


def test_kill_tree_terminates_the_recorded_pid(monkeypatch):
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"] = argv
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(process.subprocess, "run", fake_run)
    monkeypatch.setattr(process.os, "kill", lambda pid, sig: seen.setdefault("kill", pid))
    assert process.kill_tree(4321) is True
    if os.name == "nt":
        assert seen["argv"] == ["taskkill", "/PID", "4321", "/T", "/F"]
    else:
        assert seen["kill"] == 4321


def test_kill_tree_reports_a_failed_kill_without_raising(monkeypatch):
    monkeypatch.setattr(process.subprocess, "run",
                        lambda *a, **k: subprocess.CompletedProcess(a[0], 1, "", "not found"))

    def dead(pid, sig):
        raise OSError("no such process")

    monkeypatch.setattr(process.os, "kill", dead)
    assert process.kill_tree(4321) is False


def test_a_git_process_anywhere_below_the_run_is_found():
    # devin(10) -> node(11) -> git(12) -> sh(13) -> pytest(14); an MCP server (20) beside it
    table = [(10, 1, "devin.exe"), (11, 10, "node.exe"), (12, 11, "git.exe"),
             (13, 12, "sh.exe"), (14, 13, "python.exe"), (20, 10, "uv.exe")]
    assert process.git_descendant(10, table) == "git.exe"
    assert process.git_descendant(20, table) is None               # not in that subtree
    posix = [(10, 1, "devin"), (11, 10, "git-remote-https"), (30, 1, "git")]
    assert process.git_descendant(10, posix) == "git-remote-https"
    mcp_only = [(10, 1, "devin"), (11, 10, "python"), (12, 10, "uv")]
    assert process.git_descendant(10, mcp_only) is None             # children alone mean nothing
    looped = [(10, 1, "devin"), (11, 10, "a"), (10, 11, "devin")]
    assert process.git_descendant(10, looped) is None                # a cycle never hangs
    assert process.git_descendant(0, table) is None


def test_the_live_process_table_reads():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"])
    try:
        pids = {pid for pid, _, _ in process._process_table()}
        assert child.pid in pids
    finally:
        child.kill()
        child.wait()
