"""Console-hider liveness: pid file, heartbeat, helper spawn/terminate and ensure_running.
Split out of console_hider (see its docstring for the whole story)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

from agentflow_loop.console_hider_policy import (HEARTBEAT_FILE, PID_FILE, STALE_AFTER_S, enabled)

if TYPE_CHECKING:
    from agentflow_loop.console_hider import Hider

def _pid_path(state_dir) -> Path:
    return Path(state_dir) / PID_FILE


def _heartbeat_path(state_dir) -> Path:
    return Path(state_dir) / HEARTBEAT_FILE


def read_liveness(state_dir, *, pid_alive=None, now=None) -> SimpleNamespace:
    """(pid, alive, heartbeat_age_s, stale) of the recorded helper; missing or
    unreadable files degrade to pid=None."""
    from agentflow_loop import shell_liveness, state
    try:
        pid, started = state._read_lock(_pid_path(state_dir))
    except OSError:
        pid, started = None, None
    alive = pid is not None and state._pid_alive(pid, started, pid_alive)
    age = None
    try:
        now_ts = shell_liveness._now_ts(now)
        beat = json.loads(_heartbeat_path(state_dir).read_text(encoding="utf-8"))
        age = max(0.0, now_ts - datetime.fromisoformat(str(beat["at"])).timestamp())
    except (OSError, ValueError, KeyError, TypeError):
        pass
    stale = alive and age is not None and age >= STALE_AFTER_S
    return SimpleNamespace(pid=pid, alive=alive, heartbeat_age_s=age, stale=stale)


def _recorded_our_launcher(owner, started, pid: int, parent_pid: int | None) -> bool:
    """Does the pid file name this process's own venv-trampoline launcher? One rule
    with the supervisor's claim: see shell_liveness._recorded_our_launcher."""
    from agentflow_loop import shell_liveness
    return shell_liveness._recorded_our_launcher(owner, started, pid, parent_pid)


def claim(state_dir, pid: int, *, pid_alive=None, parent_pid: int | None = None) -> bool:
    """Take the pid file for `pid`: created exclusively, already naming `pid`, or
    reclaimed from a dead/recycled owner. False while a live owner holds it.
    `parent_pid` is the launcher that may have pre-recorded the file on this
    helper's behalf: a Windows venv `pythonw.exe` is a trampoline, so the pid the
    spawner adopted is the launcher's, never the real helper's. That owner counts
    as ours (and the file is rewritten to `pid`) only via _recorded_our_launcher;
    anywhere else a parent in the file is simply another owner."""
    from agentflow_loop import shell_liveness, state
    path = _pid_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                owner, started = state._read_lock(path)
            except OSError:
                owner, started = None, None
            if owner == pid:
                return True
            if _recorded_our_launcher(owner, started, pid, parent_pid):
                adopt(state_dir, pid)
                return True
            if owner is not None and state._pid_alive(owner, started, pid_alive):
                return False
            try:
                path.unlink()
            except OSError:
                return False
            continue
        os.write(fd, json.dumps({"pid": pid, "started": shell_liveness._proc_started(pid)}).encode())
        os.close(fd)
        return True
    return False


def adopt(state_dir, pid: int) -> None:
    from agentflow_loop import shell_liveness
    _pid_path(state_dir).write_text(
        json.dumps({"pid": pid, "started": shell_liveness._proc_started(pid)}), encoding="utf-8")


def release(state_dir) -> None:
    from agentflow_loop import state
    path = _pid_path(state_dir)
    try:
        owner, _ = state._read_lock(path)
        if owner == os.getpid():
            path.unlink(missing_ok=True)
    except OSError:
        pass


def write_heartbeat(state_dir, hider: Hider | None = None) -> None:
    try:
        data = {"pid": os.getpid(), "at": datetime.now().astimezone().isoformat(),
                "hidden": getattr(hider, "hidden", 0), "kept": getattr(hider, "kept", 0)}
        path = _heartbeat_path(state_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:                                                    # noqa: BLE001
        pass


def _pythonw() -> str:
    if os.name == "nt":
        candidate = Path(sys.executable).with_name("pythonw.exe")
        if candidate.exists():
            return str(candidate)
    return sys.executable


def default_spawn(settings) -> int | None:
    """Launch the helper windowless. None (and no process) under pytest, so a
    test that reaches the tick never starts a real, machine-wide hider."""
    if "PYTEST_CURRENT_TEST" in os.environ:
        return None
    from agentflow_loop.config import REPO_ROOT
    no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    proc = subprocess.Popen(
        [_pythonw(), "-m", "agentflow_loop.cli", "console-hider"], cwd=str(REPO_ROOT),
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=no_window | new_group, close_fds=True)
    return proc.pid


def _cmdline(pid: int) -> str:
    """The command line of `pid` (PowerShell CIM, windowless); "" when unreadable."""
    try:
        done = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine"],
            capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return done.stdout.strip() if done.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""


def is_our_helper(cmdline: str) -> bool:
    low = (cmdline or "").lower().replace("\\", "/")
    return "agentflow_loop.cli" in low and "console-hider" in low


def terminate_helper(pid: int, *, cmdline=None, kill=None) -> bool:
    """Kill a hung helper - only a process whose command line is our own
    `agentflow_loop.cli console-hider`; anything else sitting on a recycled pid
    is left alone. True when it was terminated."""
    try:
        if not is_our_helper((cmdline or _cmdline)(int(pid))):
            return False
        if kill is not None:
            return bool(kill(int(pid)))
        done = subprocess.run(["taskkill", "/F", "/PID", str(int(pid))], capture_output=True,
                              text=True, timeout=30, stdin=subprocess.DEVNULL,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return done.returncode == 0
    except (OSError, subprocess.SubprocessError, ValueError):
        return False


def ensure_running(settings, *, spawn=None, pid_alive=None, terminate=None) -> str:
    """Start the helper when enabled and not alive. One of "disabled",
    "already_running", "started", "reclaimed" or "failed". A helper that is alive
    but hung (stale heartbeat) is terminated - after its command line is verified
    to be ours - and its pid file removed before the restart; if it cannot be
    terminated the outcome is "failed" and the doctor row keeps saying why.
    Never raises."""
    try:
        if not enabled(settings):
            return "disabled"
        state_dir = settings.state_dir
        before = read_liveness(state_dir, pid_alive=pid_alive)
        if before.alive and not before.stale:
            return "already_running"
        if before.alive and before.stale:
            if not (terminate or terminate_helper)(before.pid):
                return "failed"
            try:
                _pid_path(state_dir).unlink(missing_ok=True)
            except OSError:
                return "failed"
        if not claim(state_dir, os.getpid(), pid_alive=pid_alive):
            return "already_running"
        try:
            pid = (spawn or (lambda: default_spawn(settings)))()
        except Exception:                                                # noqa: BLE001
            pid = None
        if not pid:
            release(state_dir)
            return "failed"
        adopt(state_dir, int(pid))
        return "reclaimed" if before.pid is not None else "started"
    except Exception:                                                    # noqa: BLE001
        return "failed"


