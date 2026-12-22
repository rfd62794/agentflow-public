"""Is that pid alive? Windows needs care here.

os.kill() TERMINATES a process on Windows rather than probing it, and OpenProcess
returns a 64-bit HANDLE that ctypes truncates to a 32-bit int unless restype is
declared. Both mistakes are easy and both are destructive.
"""

from __future__ import annotations

import ctypes
import os
import signal
import subprocess
from ctypes import wintypes

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_kernel32 = None


def _get_kernel32():
    global _kernel32
    if _kernel32 is None:
        dll = ctypes.WinDLL("kernel32", use_last_error=True)
        dll.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        dll.OpenProcess.restype = wintypes.HANDLE
        dll.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        dll.GetExitCodeProcess.restype = wintypes.BOOL
        dll.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        dll.GetProcessTimes.restype = wintypes.BOOL
        dll.CloseHandle.argtypes = [wintypes.HANDLE]
        dll.CloseHandle.restype = wintypes.BOOL
        _kernel32 = dll
    return _kernel32


def process_started(pid: int) -> float | None:
    """The live process's creation time as a Unix epoch float, or None when
    unreadable. Windows only (GetProcessTimes) - the harness runs there; a
    None elsewhere is safe because it only ever fails a comparison."""
    if os.name != "nt" or pid <= 0:
        return None
    kernel32 = _get_kernel32()
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        creation, exit_t, kernel_t, user_t = (wintypes.FILETIME() for _ in range(4))
        if not kernel32.GetProcessTimes(handle, ctypes.byref(creation), ctypes.byref(exit_t),
                                        ctypes.byref(kernel_t), ctypes.byref(user_t)):
            return None
        ticks = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
        return (ticks - 116444736000000000) / 10_000_000  # FILETIME epoch 1601 -> Unix 1970
    finally:
        kernel32.CloseHandle(handle)


def pid_alive(pid: int, proc_started: float | None = None) -> bool:
    """Live AND - when proc_started is given - still the process the record
    named: its creation time must match within 5 s, so a recycled pid fails
    even though the pid itself is live. proc_started=None keeps the old
    pid-only behaviour for records written before the stamp existed."""
    if pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        alive = True
    else:
        kernel32 = _get_kernel32()
        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            alive = code.value == _STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    if not alive or proc_started is None:
        return alive
    live_started = process_started(pid)
    return live_started is not None and abs(live_started - proc_started) <= 5


def _process_table() -> list[tuple[int, int, str]]:
    """(pid, parent pid, name) for every process, or [] when the table cannot be read."""
    if os.name == "nt":
        cmd = ["powershell", "-NoProfile", "-NonInteractive", "-Command",
               "Get-CimInstance Win32_Process | ForEach-Object "
               "{ \"$($_.ProcessId) $($_.ParentProcessId) $($_.Name)\" }"]
    else:
        cmd = ["ps", "-eo", "pid=,ppid=,comm="]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                             timeout=20, creationflags=_NO_WINDOW).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    table = []
    for line in out.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            table.append((int(parts[0]), int(parts[1]), parts[2].strip()))
    return table


def git_descendant(pid: int, table: list[tuple[int, int, str]] | None = None) -> str | None:
    """The name of a git process below `pid` (git, git.exe, git-remote-https...), or None.

    A git command in a run's tree means the run is waiting on it - a push whose pre-push
    hook runs a test suite, a commit hook - not wedged. Only git counts: a Devin process
    always has other children (its MCP servers), so "has children" would say nothing."""
    if pid <= 0:
        return None
    table = _process_table() if table is None else table
    children: dict[int, list[tuple[int, str]]] = {}
    for p, parent, name in table:
        children.setdefault(parent, []).append((p, name))
    stack, seen = [pid], {pid}
    while stack:
        for child, name in children.get(stack.pop(), []):
            if child in seen:
                continue
            seen.add(child)
            base = os.path.basename(name).lower()
            if base == "git" or base.startswith(("git.", "git-")):
                return base
            stack.append(child)
    return None


def terminate_tree(pid: int) -> bool:
    """Gracefully ask the recorded pid's tree to end; kill_tree is the forced
    follow-up when the grace window expires.

    Same rule as kill_tree: only a pid the harness itself recorded is ever
    handed here. Windows `taskkill /T` without `/F` sends the close message a
    process may honour (flush, detach, exit); POSIX gets SIGTERM. A nonzero
    exit - the pid already gone - is False, never raised.
    """
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            result = subprocess.run(
                ["taskkill", "/PID", str(pid), "/T"],
                capture_output=True, text=True, stdin=subprocess.DEVNULL,
                creationflags=_NO_WINDOW,
            )
        except OSError:
            return False
        return result.returncode == 0
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return False
    return True


def kill_tree(pid: int) -> bool:
    """Terminate the process the harness recorded, and its children.

    The only caller hands over the pid from the run record — a process the
    harness itself launched and owns. A missing or dead pid returns False and
    nothing else is touched. On Windows `taskkill /T` takes the whole tree, so a
    run that spawned children (a devin.exe that forked shell commands) does not
    leave them holding the worktree. A nonzero exit — the pid already exited —
    is reported as False, never raised.
    """
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            result = subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True, text=True, stdin=subprocess.DEVNULL,
                creationflags=_NO_WINDOW,
            )
        except OSError:
            return False
        return result.returncode == 0
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return False
    return True
