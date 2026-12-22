import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from devin_cli_mcp import launch

FAKE = str(Path(__file__).parent / "fake_cli.py")


def test_run_blocking_captures_exit_code_and_output(tmp_path):
    result = launch.run_blocking([sys.executable, FAKE, "ok"], tmp_path, timeout=30)
    assert result.exit_code == 0
    assert "fake: done" in result.stdout
    assert result.timed_out is False


def test_run_blocking_reports_a_nonzero_exit(tmp_path):
    result = launch.run_blocking([sys.executable, FAKE, "fail"], tmp_path, timeout=30)
    assert result.exit_code == 3


def test_run_blocking_times_out_without_hanging_the_caller(tmp_path):
    result = launch.run_blocking([sys.executable, FAKE, "hang"], tmp_path, timeout=1)
    assert result.timed_out is True


def test_launch_detached_returns_a_pid_and_writes_the_log(tmp_path):
    log = tmp_path / "run.log"
    pid = launch.launch_detached([sys.executable, FAKE, "ok"], tmp_path, log)
    assert pid > 0
    for _ in range(50):
        if log.exists() and "fake: done" in log.read_text(encoding="utf-8"):
            break
        time.sleep(0.1)
    assert "fake: done" in log.read_text(encoding="utf-8")


def test_the_child_does_not_inherit_the_controller_venv(tmp_path, monkeypatch):
    monkeypatch.setenv("VIRTUAL_ENV", r"C:\controller\.venv")
    monkeypatch.setenv(
        "PATH", os.pathsep.join([r"C:\controller\.venv\Scripts", os.path.dirname(sys.executable)])
    )
    result = launch.run_blocking([sys.executable, FAKE, "echo-env"], tmp_path, timeout=30)
    assert ".venv" not in result.stdout


def test_a_missing_executable_raises_launch_error(tmp_path):
    try:
        launch.launch_detached(["C:\\nope\\nothing.exe"], tmp_path, tmp_path / "l.log")
    except launch.LaunchError:
        return
    raise AssertionError("expected LaunchError")


def test_launch_detached_binds_the_tree_to_a_hidden_desktop(tmp_path, monkeypatch):
    """CREATE_NEW_CONSOLE+SW_HIDE only hides the direct child; console
    grandchildren (git/powershell under a console-less watcher) still popped.
    The desktop spawn confines the whole tree - assert launch_detached uses it
    when a desktop is available."""
    sentinel = MagicMock(pid=4321)
    seen = {}
    monkeypatch.setattr(launch, "_hidden_desktop", lambda: r"WinSta0\agentflow-dispatch")
    monkeypatch.setattr(launch, "_create_process",
                        lambda argv, cwd, **kw: (seen.setdefault("kw", kw), sentinel)[1])
    monkeypatch.setattr(launch.os, "open", lambda *a, **k: 0)
    monkeypatch.setattr(launch.os, "close", lambda fd: None)
    monkeypatch.setattr(launch, "_inheritable_os_handle", lambda fd: fd)
    assert launch.launch_detached(["x"], tmp_path, tmp_path / "r.log") == 4321
    assert seen["kw"]["desktop"] == r"WinSta0\agentflow-dispatch"
    assert seen["kw"]["flags"] == launch._CREATE_FLAGS


def test_launch_detached_falls_back_to_hidden_console_without_a_desktop(
        tmp_path, monkeypatch):
    fake = MagicMock(pid=1)
    monkeypatch.setattr(launch, "_hidden_desktop", lambda: None)
    # Simulate Windows without touching the global os.name (pathlib reads it): swap
    # launch's `os` for a proxy, and supply the Windows-only subprocess names POSIX lacks.
    class _Info:
        dwFlags = 0
        wShowWindow = 0
    class _OsNt:
        name = "nt"
        def __getattr__(self, attr):
            return getattr(os, attr)
    monkeypatch.setattr(launch, "os", _OsNt())
    for attr, value in (("STARTUPINFO", _Info), ("STARTF_USESHOWWINDOW", 1), ("SW_HIDE", 0)):
        if not hasattr(subprocess, attr):
            monkeypatch.setattr(subprocess, attr, value, raising=False)
    with patch("devin_cli_mcp.launch.subprocess.Popen", return_value=fake) as popen:
        assert launch.launch_detached(["x"], tmp_path, tmp_path / "r.log") == 1
    si = popen.call_args.kwargs["startupinfo"]
    assert si.wShowWindow == subprocess.SW_HIDE


def test_launch_detached_falls_back_when_the_desktop_spawn_fails(tmp_path, monkeypatch):
    fake = MagicMock(pid=1)
    monkeypatch.setattr(launch, "_hidden_desktop", lambda: r"WinSta0\agentflow-dispatch")
    monkeypatch.setattr(launch, "_create_process",
                        lambda *a, **kw: (_ for _ in ()).throw(OSError("denied")))
    monkeypatch.setattr(launch.os, "open", lambda *a, **k: 0)
    monkeypatch.setattr(launch.os, "close", lambda fd: None)
    monkeypatch.setattr(launch, "_inheritable_os_handle", lambda fd: fd)
    with patch("devin_cli_mcp.launch.subprocess.Popen", return_value=fake) as popen:
        assert launch.launch_detached(["x"], tmp_path, tmp_path / "r.log") == 1
    assert "hidden console instead" in (tmp_path / "r.log").read_text()


def test_env_block_is_sorted_and_double_null_terminated():
    block = launch._env_block({"beta": "2", "ALPHA": "1", "zulu": "3"})
    assert block.endswith("\x00\x00")
    entries = [e for e in block.split("\x00") if e]
    assert entries == ["ALPHA=1", "beta=2", "zulu=3"]


@pytest.mark.windows_only(reason="the real probe needs CreateProcessW")
def test_create_process_runs_and_reports_exit_code(tmp_path):
    log_file = tmp_path / "child.log"
    nul_fd = os.open("NUL", os.O_RDONLY)
    log_fd = os.open(str(log_file), os.O_WRONLY | os.O_CREAT)
    try:
        proc = launch._create_process(
            ["cmd.exe", "/c", "echo DESKTOP_SPAWN & exit 7"],
            tmp_path, flags=0, env=dict(os.environ),
            stdin_handle=launch._inheritable_os_handle(nul_fd),
            stdout_handle=launch._inheritable_os_handle(log_fd),
            desktop=launch._hidden_desktop())
        assert proc.wait(timeout=20) == 7
        assert proc.poll() == 7
    finally:
        os.close(nul_fd)
        os.close(log_fd)
    assert "DESKTOP_SPAWN" in log_file.read_text()
