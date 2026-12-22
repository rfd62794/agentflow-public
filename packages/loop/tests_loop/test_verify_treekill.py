"""verify._run on a timeout kills the whole process tree, not just the launcher.

The 2026-10-01 "zombie verify": `_run` used `subprocess.run(..., timeout=...)`, whose
timeout kills only the direct child (the pytest launcher). The workers it fanned out
(pytest-xdist `-n`) inherited stdout/stderr and kept the pipes open, so the post-kill
`communicate()` waited for EOF forever - a devin-tower `agentflow verify` and the sonnet
verifier on #451/#452 wedged with ~20 idle python processes. (On POSIX `subprocess.run`
only waits for the launcher after the kill, so it returns - but the workers are orphaned
and keep running; the orphan check below catches that shape too.)

These live in their own file because test_verify.py is already past 600 lines.
"""

import subprocess
import sys
import time

from agentflow_loop import verify
from tests_loop.test_procs import _pid_alive

# The launcher fans out a sleeper that inherits its stdout/stderr and writes nothing,
# prints a line of its own (the partial output a timeout must keep), then sleeps too.
_LAUNCHER = (
    "import subprocess, sys, time\n"
    "child = subprocess.Popen([sys.executable, '-c',\n"
    "    'import os, sys, time; open(sys.argv[1], \"w\").write(str(os.getpid())); time.sleep(60)',\n"
    "    sys.argv[1]])\n"
    "print('launcher started', flush=True)\n"
    "time.sleep(60)\n"
)


def _wait_gone(pid: int, within: float = 5.0) -> bool:
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.1)
    return False


def _timed_out_run(tmp_path, suffix: str = ""):
    launcher = tmp_path / "launcher.py"
    launcher.write_text(_LAUNCHER, encoding="utf-8")
    pidfile = tmp_path / "child.pid"
    command = f'"{sys.executable}" "{launcher}" "{pidfile}"{suffix}'
    start = time.monotonic()
    code, out = verify._run(command, tmp_path, 3)
    return code, out, time.monotonic() - start, pidfile


def _assert_tree_killed(code, out, elapsed, pidfile):
    assert elapsed < 3 + 12, f"took {elapsed:.1f}s - the orphaned child's pipes blocked the kill"
    assert pidfile.exists(), "the sleeper child never started"
    child = int(pidfile.read_text(encoding="utf-8").strip())
    assert _wait_gone(child), "the sleeper child outlived the timed-out verify"
    assert code == 1
    assert out.rstrip().endswith("<timed out>")
    assert "launcher started" in out             # the partial output survives the kill


def test_a_timed_out_launcher_and_its_child_both_die(tmp_path):
    _assert_tree_killed(*_timed_out_run(tmp_path))


def test_a_timed_out_shell_chain_kills_the_whole_tree(tmp_path):
    # `&&` sends the command through a shell: shell -> launcher -> sleeper, all killed.
    _assert_tree_killed(*_timed_out_run(tmp_path, " && echo never"))


def test_run_hands_the_tree_kill_its_shell_choice_and_a_new_process_group(monkeypatch, tmp_path):
    seen = {}

    def fake(command, cwd=None, **kw):
        seen.update(kw, command=command, cwd=cwd)
        return 0, "ok"

    monkeypatch.setattr(verify.procs, "run_killing_tree", fake)
    assert verify._run("echo a && echo b", tmp_path, 7) == (0, "ok")
    assert seen["shell"] is True and seen["timeout"] == 7 and seen["cwd"] == tmp_path
    # Windows: a new process group alongside procs' own CREATE_NO_WINDOW (0 on POSIX,
    # where procs starts a new session instead).
    assert seen["creationflags"] == getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)


def test_a_timeout_keeps_the_contract_code_1_with_a_marker(monkeypatch, tmp_path):
    monkeypatch.setattr(verify.procs, "run_killing_tree", lambda *a, **kw: (
        "timeout", "timed out after 7s; process tree killed: 3 passed so far"))
    code, out = verify._run("uv run pytest", tmp_path, 7)
    assert code == 1
    assert "3 passed so far" in out and out.endswith("\n<timed out>")


def test_a_missing_executable_is_still_reported_not_raised(tmp_path):
    code, out = verify._run("no-such-binary-agentflow-xyz --flag", tmp_path, 5)
    assert code == 1 and "could not run" in out   # an error text, not an exception
