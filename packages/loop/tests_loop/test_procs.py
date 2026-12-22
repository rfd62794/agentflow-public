"""procs.run_killing_tree: a timeout kills the whole process tree, not just the shell.

The regression case is the 2026-09-26 incident: precheck's `run` used
`subprocess.run(command, shell=True, timeout=...)`. On Windows, `TimeoutExpired`'s
cleanup kills only the `cmd.exe` shell; a grandchild the shell started (there, `uv run
pytest` -> `pytest.exe` -> `python`) inherited the stdout/stderr pipe handles and kept
them open, so the post-kill `communicate()` blocked until the grandchild exited on its
own - the tick held `tick.lock` for ~45 minutes past the configured timeout.

The first test below reproduces that shape for real (a shell command that starts a
python grandchild sleeping well past the timeout) and checks the grandchild is
actually gone afterward - not just that `run_killing_tree` returned. The POSIX kill
path (`os.killpg`) can't be exercised for real on this Windows box, so it is tested
through the same seams `_kill_tree`/`run_killing_tree` use, per the 0-skip floor -
no skip markers.
"""

import os
import signal
import subprocess
import sys
import time
from types import SimpleNamespace

from agentflow_loop import procs


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}"],
            capture_output=True, text=True, creationflags=procs._NO_WINDOW,
        ).stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return not _zombie(pid)


def _zombie(pid: int) -> bool:
    # A killed process whose parent is gone is reparented to pid 1 and stays a zombie
    # until pid 1 reaps it. kill(pid, 0) still succeeds on a zombie, but it runs nothing
    # and holds no pipes - it is dead. Some container inits (claude-cloud's
    # firecracker process_api) reap lazily, so the zombie lingers for a second or two
    # and this test failed on Linux in isolation even though the kill had worked.
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as f:
            return f.read().rpartition(")")[2].split()[0] == "Z"
    except OSError:
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)],
                               capture_output=True, text=True).stdout.strip()
        return state.startswith("Z")


def _gone_within(pid: int, timeout: float = 5.0, step: float = 0.1) -> bool:
    # The group kill is sent before run_killing_tree returns, but on a busy box the
    # orphaned grandchild may not have died (or been turned into a zombie) by the time
    # we look. Poll briefly instead of checking once; a grandchild that truly survived
    # is still alive after the deadline, so the assertion stays strict.
    deadline = time.monotonic() + timeout
    while True:
        if not _pid_alive(pid):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(step)


def test_a_timeout_kills_the_whole_tree_not_just_the_shell(tmp_path):
    # A shell command whose child (the python interpreter) outlives a naive kill of
    # just the shell - the exact shape of the 2026-09-26 hang. The grandchild writes
    # its own pid before sleeping so we can prove it is gone afterward, not just that
    # run_killing_tree returned.
    pidfile = tmp_path / "grandchild.pid"
    script = tmp_path / "grandchild.py"
    script.write_text(
        "import os, sys, time\n"
        "open(sys.argv[1], 'w').write(str(os.getpid()))\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    command = f'"{sys.executable}" "{script}" "{pidfile}"'

    start = time.monotonic()
    code, note = procs.run_killing_tree(command, cwd=tmp_path, timeout=2)
    elapsed = time.monotonic() - start

    assert code == "timeout"
    assert "timed out after 2s" in note and "process tree killed" in note
    assert elapsed < 15, f"took {elapsed:.1f}s - the grandchild's pipes blocked the kill"

    assert pidfile.exists(), "the grandchild never got to run at all"
    grandchild_pid = int(pidfile.read_text().strip())
    assert _gone_within(grandchild_pid), "the grandchild is still running 5s after the kill"


def test_a_completed_command_returns_its_combined_output(tmp_path):
    code, out = procs.run_killing_tree(
        f'"{sys.executable}" -c "print(1+1)"', cwd=tmp_path, timeout=15)
    assert code == 0 and out.strip() == "2"


def test_a_nonzero_exit_is_returned_untouched(tmp_path):
    code, out = procs.run_killing_tree(
        f'"{sys.executable}" -c "import sys; sys.exit(5)"', cwd=tmp_path, timeout=15)
    assert code == 5


# --- the POSIX kill path: exercised through the seams, not a real POSIX process -------


def test_kill_tree_kills_the_process_group_on_posix(monkeypatch):
    # os.getpgid/killpg don't exist on this (Windows) os module at all, so they need
    # raising=False - the POSIX branch is exercised through these seams, per the
    # 0-skip floor, since it can't run for real on this box.
    calls = []
    monkeypatch.setattr(procs.os, "name", "posix")
    monkeypatch.setattr(procs.os, "getpgid", lambda pid: pid + 1000, raising=False)
    monkeypatch.setattr(procs.os, "killpg", lambda pgid, sig: calls.append(("killpg", pgid, sig)),
                        raising=False)
    proc = SimpleNamespace(pid=555, kill=lambda: calls.append(("kill",)))

    procs._kill_tree(proc)

    sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)   # SIGKILL doesn't exist on Windows
    assert ("killpg", 1555, sigkill) in calls
    assert ("kill",) in calls    # belt-and-suspenders direct kill, same as the nt path


def test_kill_tree_survives_an_already_dead_group_on_posix(monkeypatch):
    monkeypatch.setattr(procs.os, "name", "posix")
    monkeypatch.setattr(procs.os, "getpgid", lambda pid: pid, raising=False)
    monkeypatch.setattr(procs.os, "killpg",
                        lambda pgid, sig: (_ for _ in ()).throw(ProcessLookupError()),
                        raising=False)
    proc = SimpleNamespace(pid=1, kill=lambda: None)

    procs._kill_tree(proc)                     # must not raise


def test_run_killing_tree_starts_a_new_session_on_posix(monkeypatch, tmp_path):
    seen = {}

    class ImmediateProc:
        pid = 1
        returncode = 0

        def communicate(self, timeout=None):
            return "ok", ""

    def fake_popen(*args, **kwargs):
        seen.update(kwargs)
        return ImmediateProc()

    monkeypatch.setattr(procs.os, "name", "posix")
    monkeypatch.setattr(procs.subprocess, "Popen", fake_popen)

    code, out = procs.run_killing_tree("echo hi", cwd=tmp_path, timeout=5)

    assert code == 0 and out == "ok"
    assert seen.get("start_new_session") is True   # one process group for the whole tree
