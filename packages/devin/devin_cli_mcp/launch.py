"""Process launching, and nothing else. Knows nothing about Devin or directives."""

from __future__ import annotations

import ctypes
import os
import subprocess
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path

from devin_cli_mcp.env import clean_env

# devin.exe is a console-subsystem binary that calls AllocConsole() when it starts
# without one attached. CREATE_NO_WINDOW only withholds a console at creation, so a
# headless launch got a brand-new *visible* console a moment later (every dispatch
# grew a conhost.exe child and a window on Robert's desktop, 2026-09-23). Handing the
# child a console at creation time that is created hidden makes its own AllocConsole
# a no-op (a process that already has a console cannot allocate another), and the
# hidden one stays hidden. STARTF_USESHOWWINDOW/SW_HIDE is honoured by conhost; the
# laptop keeps conhost as its default terminal for exactly this reason.
# Dispatched runs and everything they spawn (pytest suites included) run
# BelowNormal on Windows: the tasks themselves register at Normal (Priority 4,
# install_task.py) so interactive work always wins CPU - without an explicit
# class the child would inherit Normal and defeat the design (laptop #1488).
_CREATE_FLAGS = (subprocess.CREATE_NEW_CONSOLE | subprocess.BELOW_NORMAL_PRIORITY_CLASS) \
    if os.name == "nt" else 0


def _hidden_console() -> "subprocess.STARTUPINFO | None":
    if os.name != "nt":
        return None
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = subprocess.SW_HIDE
    return info


# --- hidden-desktop spawn (Windows only) ------------------------------------
# Same mechanism as directive_queue_mcp.runner's: lpDesktop confines the whole
# process tree, but CPython's subprocess drops it, so the desktop only takes
# effect through CreateProcessW called directly. Kept local (not imported from
# the queue package) because this package declares no dependency on it.
# 2026-10-09: watcher/resume trees spawned here flashed visible consoles from
# console-less grandchildren (git/powershell under pythonw) - the desktop is
# the only flag that covers descendants, not just the direct child.

_DESKTOP_NAME = "agentflow-dispatch"
_desktop_handle = None

_STARTF_USESTDHANDLES = 0x00000100
_STARTF_USESHOWWINDOW = 0x00000001
_CREATE_UNICODE_ENVIRONMENT = 0x00000400
_SW_HIDE = 0
_WAIT_OBJECT_0 = 0
_WAIT_TIMEOUT = 0x00000102
_INFINITE = 0xFFFFFFFF


def _hidden_desktop() -> str | None:
    """The `WinSta0\\<desktop>` path confining a process tree off the screen."""
    if os.name != "nt":
        return None
    global _desktop_handle
    if _desktop_handle:
        return f"WinSta0\\{_DESKTOP_NAME}"
    try:
        user32 = ctypes.windll.user32
        user32.CreateDesktopW.argtypes = [
            wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPVOID,
            wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID]
        user32.CreateDesktopW.restype = wintypes.HANDLE
        handle = user32.CreateDesktopW(_DESKTOP_NAME, None, None, 0, 0x000F01FF, None)
        if not handle:
            return None
        _desktop_handle = handle
        return f"WinSta0\\{_DESKTOP_NAME}"
    except Exception:                                                    # noqa: BLE001
        return None


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD), ("lpReserved", wintypes.LPCWSTR),
        ("lpDesktop", wintypes.LPCWSTR), ("lpTitle", wintypes.LPCWSTR),
        ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD), ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
        ("lpReserved2", wintypes.LPVOID), ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE), ("hStdError", wintypes.HANDLE),
    ]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD),
    ]


class _DesktopProcess:
    """The Popen-shaped slice callers use: pid/poll/wait/terminate."""

    def __init__(self, handle: int, pid: int, args):
        self._handle = handle
        self.pid = pid
        self.args = args
        self.returncode: int | None = None

    def poll(self) -> int | None:
        if self.returncode is None:
            k = ctypes.windll.kernel32
            if k.WaitForSingleObject(self._handle, 0) == _WAIT_OBJECT_0:
                code = wintypes.DWORD()
                k.GetExitCodeProcess(self._handle, ctypes.byref(code))
                self.returncode = code.value
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        ms = _INFINITE if timeout is None else max(0, int(timeout * 1000))
        hit = ctypes.windll.kernel32.WaitForSingleObject(self._handle, ms)
        self.poll()
        if hit == _WAIT_TIMEOUT:
            raise subprocess.TimeoutExpired(self.args, timeout)
        return self.returncode

    def terminate(self) -> None:
        ctypes.windll.kernel32.TerminateProcess(self._handle, 1)

    kill = terminate

    def __del__(self):
        try:
            handle = getattr(self, "_handle", None)
            if handle:
                ctypes.windll.kernel32.CloseHandle(handle)
                self._handle = None
        except Exception:                                                # noqa: BLE001
            pass                        # interpreter teardown may beat ctypes


def _env_block(env: dict[str, str]) -> str:
    """The double-null-terminated block CreateProcessW's lpEnvironment wants."""
    items = sorted(env.items(), key=lambda kv: kv[0].upper())
    return "".join(f"{k}={v}\x00" for k, v in items) + "\x00"


def _create_process(command: list[str], cwd: Path, *, flags: int,
                    env: dict[str, str], stdin_handle, stdout_handle,
                    stderr_handle=None, desktop: str) -> _DesktopProcess:
    """CreateProcessW honoring lpDesktop. Raises OSError - callers fall back."""
    kernel32 = ctypes.windll.kernel32
    si = _STARTUPINFOW()
    si.cb = ctypes.sizeof(si)
    si.lpDesktop = desktop
    si.dwFlags = _STARTF_USESTDHANDLES | _STARTF_USESHOWWINDOW
    si.wShowWindow = _SW_HIDE
    si.hStdInput = stdin_handle
    si.hStdOutput = stdout_handle
    si.hStdError = stderr_handle if stderr_handle is not None else stdout_handle
    pi = _PROCESS_INFORMATION()
    cmdline = ctypes.create_unicode_buffer(
        command if isinstance(command, str) else subprocess.list2cmdline(command))
    envbuf = ctypes.create_unicode_buffer(_env_block(env))
    ok = kernel32.CreateProcessW(
        None, cmdline, None, None, True,
        flags | _CREATE_UNICODE_ENVIRONMENT,
        envbuf, str(cwd), ctypes.byref(si), ctypes.byref(pi))
    if not ok:
        raise ctypes.WinError()
    kernel32.CloseHandle(pi.hThread)
    return _DesktopProcess(int(pi.hProcess), int(pi.dwProcessId), command)


def _inheritable_os_handle(fd: int) -> int:
    """The Win32 HANDLE for a Python fd, marked inheritable for the child."""
    import msvcrt
    os.set_inheritable(fd, True)
    return msvcrt.get_osfhandle(fd)


def _on_hidden_desktop(fn):
    """Run fn on a thread bound to the hidden desktop - children it spawns
    land there too (a new process takes its creator thread's desktop)."""
    if os.name != "nt":
        return fn()
    import threading
    result = {}

    def runner():
        hdesk = ctypes.windll.user32.OpenDesktopW(_DESKTOP_NAME, 0, False, 0x000F01FF)
        if hdesk:
            ctypes.windll.user32.SetThreadDesktop(hdesk)
        try:
            result["value"] = fn()
        except Exception as exc:                                         # noqa: BLE001
            result["error"] = exc

    if not _hidden_desktop():
        return fn()
    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    thread.join()
    if "error" in result:
        raise result["error"]
    return result["value"]


def _spawn_on_desktop(argv, cwd, log_file, env) -> "_DesktopProcess | None":
    """Best invisibility: lpDesktop via CreateProcessW; None when unavailable."""
    desktop = _hidden_desktop()
    if not desktop:
        return None
    nul_fd = None
    try:
        nul_fd = os.open("NUL", os.O_RDONLY)
        return _create_process(
            argv, cwd, flags=_CREATE_FLAGS, env=env,
            stdin_handle=_inheritable_os_handle(nul_fd),
            stdout_handle=_inheritable_os_handle(log_file.fileno()),
            desktop=desktop)
    finally:
        if nul_fd is not None:
            os.close(nul_fd)


class LaunchError(Exception):
    """The process could not be started; nothing is running."""


@dataclass(frozen=True)
class Result:
    exit_code: int
    stdout: str
    timed_out: bool


def _run(cmdline: list[str] | str, cwd: Path, timeout: int) -> Result:
    try:
        # Bound to the hidden desktop so a probe child's own console-creating
        # descendants (git/powershell under a console-less caller) can't pop.
        completed = _on_hidden_desktop(lambda: subprocess.run(
            cmdline,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=_CREATE_FLAGS,
            startupinfo=_hidden_console(),
            stdin=subprocess.DEVNULL,
            env=clean_env(),
        ))
    except subprocess.TimeoutExpired as exc:
        return Result(exit_code=-1, stdout=(exc.stdout or ""), timed_out=True)
    except (OSError, ValueError) as exc:
        raise LaunchError(f"could not run {cmdline!r}: {exc}") from exc
    return Result(
        exit_code=completed.returncode,
        stdout=(completed.stdout or "") + (completed.stderr or ""),
        timed_out=False,
    )


def run_blocking(argv: list[str], cwd: Path, timeout: int) -> Result:
    return _run(argv, cwd, timeout)


def run_shell(command: str, cwd: Path, timeout: int) -> Result:
    """Run a command line rather than an argv list.

    On Windows the string is passed to CreateProcess verbatim: `cmd /c` strips
    one outer pair of quotes and runs the inside, so the whole command is wrapped
    in a pair. Unwrapped, a command that both starts and ends with a quote (a
    pinned interpreter path plus a quoted argument) is mangled by cmd's quote
    handling — the failure the preflight tests document.
    """
    if os.name == "nt":
        return _run(f'cmd /c "{command}"', cwd, timeout)
    return _run(["sh", "-c", command], cwd, timeout)


def launch_detached(argv: list[str], cwd: Path, log_path: Path) -> int:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    env = clean_env()
    try:
        with open(log_path, "w", encoding="utf-8") as log_file:
            try:
                process = _spawn_on_desktop(argv, cwd, log_file, env)
            except OSError as exc:
                log_file.write("[launch] hidden-desktop spawn failed "
                               f"({exc}); hidden console instead\n")
                log_file.flush()
                process = None
            if process is None:
                process = subprocess.Popen(
                    argv,
                    cwd=str(cwd),
                    stdout=log_file,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    creationflags=_CREATE_FLAGS,
                    startupinfo=_hidden_console(),
                    env=env,
                    close_fds=True,
                )
    except (OSError, ValueError) as exc:
        raise LaunchError(f"could not launch {argv[0]!r}: {exc}") from exc
    return process.pid
