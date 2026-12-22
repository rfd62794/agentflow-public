"""The background-console hider (`agentflow console-hider`).

A Windows process that starts a console program (plink.exe, node, cmd, gcloud,
python.exe ...) while it has no console of its own gets a brand-new, VISIBLE
console window for that child. Devin/Claude IDE agents, scheduled tasks and MCP
servers do this all day ("deploy terminal windows": an IDE agent ran
`gcp_ssh.run_remote`, which spawns gcloud.py, which spawns plink.exe, whose
ProxyCommand spawns gcloud.py again - one visible window each).
agentflow_core.hidden_children fixes the Python spawners (a CREATE_NO_WINDOW
default for any interpreter with the hook); it cannot fix a spawner that is not
Python. This module is the catch-all for those: a small resident helper that
asks Windows to tell it whenever a window is shown (SetWinEventHook,
EVENT_OBJECT_SHOW, WINEVENT_OUTOFCONTEXT) and hides any newly shown classic
console window (`ConsoleWindowClass`) that nobody sitting at the machine opened.

"Nobody opened it" is decided by decide(), a pure function over a process
snapshot: the console's client is the window's owner process (or, when Windows
names the conhost.exe, that conhost's parent), and the console is KEPT when that
client or any ancestor is

  - a terminal host (WindowsTerminal.exe, wt.exe, OpenConsole.exe), or
  - an interactive shell (cmd/powershell/pwsh/bash/wsl ...) launched straight
    from explorer.exe (Start menu, Win+R, a shortcut), or
  - the client itself launched straight from explorer.exe (a double-clicked
    .bat/.py/.exe),

or when the window title carries a protected marker (the `AgentFlow Devin
Overseer` tab), or when anything about the ancestry is unreadable. Hiding is
the exception that needs positive evidence; every doubt keeps the window. Windows
Terminal's own windows (CASCADIA_HOSTING_WINDOW_CLASS) are never ConsoleWindowClass
and are not even looked at.

Ancestry must be unbroken to count: the walk has to reach a normal root
(explorer, services, wininit, svchost, userinit); a dead parent, a reused pid
(parent created after its child) or the depth cap keeps the window. A console
whose title is still the bare exe path (or empty) is watched for 1.5 s after it
appears. A window decided "hide" is hidden at once (a flash would defeat the
point); for the grace after that the title is re-read, and if a protected title
(the overseer tab's) shows up the window is shown again and the restore logged.

What this does NOT protect, by design: IDE terminals (Devin, VS Code) run on
ConPTY and have no ConsoleWindowClass window, so they are never candidates - they
are safe only for that reason, not because of an ancestry rule. Consoles opened
on purpose from something that is not a terminal or explorer (an IDE's "open
external terminal", a custom launcher; Task Manager's "Run new task" is treated
as an interactive launcher like explorer) can be hidden; open them from a terminal
or set [windows] hide_background_consoles = false.

Each decision appends one line to <state_dir>/watchdog/console-hider.log (capped:
the file is trimmed to its newest half past CAP_BYTES). Liveness is a pid file
plus a heartbeat in the state dir; `ensure_running` (called from the tick, like
the hidden-children ensure step) starts the helper when it is not alive, and
`agentflow install-task console-hider` registers the same command as a logon
task with the usual 5-minute IgnoreNew retry. The `[windows]
hide_background_consoles` switch (default true on Windows) turns it off; a
running helper notices within a minute and exits.

Off Windows everything here is a documented no-op.
"""


from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import time
from ctypes import wintypes
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

# Re-exported: the public names every caller and test reaches through this module.
from agentflow_loop.console_hider_policy import *  # noqa: F401,F403
from agentflow_loop.console_hider_liveness import *  # noqa: F401,F403

# --- the event handler (pure given its seams) ---------------------------------------

class Hider:
    """Handles shown windows. seams: window_info(hwnd) -> (class, title,
    owner_pid) | None; procs() -> {pid: (ppid, name)}; hide(hwnd) -> bool;
    show(hwnd) -> bool; optional created(pid) -> creation time | None.

    decide() says hide -> the window is hidden IMMEDIATELY. If its title was still
    provisional (empty / bare exe path), it is watched for `grace_s`: poll()
    re-reads the title and, if a protected title appeared (SetConsoleTitle landed
    after the show), shows the window again and logs the restore. Counts what it
    did for the heartbeat."""

    def __init__(self, state_dir, seams, *, dry_run: bool = False, log=append_log,
                 clock=time.monotonic, grace_s: float = TITLE_GRACE_S):
        self.state_dir, self.seams, self.dry_run, self._log = state_dir, seams, dry_run, log
        self.clock, self.grace_s = clock, grace_s
        self.hidden = 0
        self.kept = 0
        self.restored = 0
        self._seen: dict[tuple, str] = {}
        self._watch: dict[int, tuple[float, int]] = {}      # hwnd -> (watch until, owner pid)

    def on_show(self, hwnd) -> Decision | None:
        info = self.seams.window_info(hwnd)
        if not info or info[0] != CONSOLE_CLASS:
            return None
        decision, hid = self._act(hwnd, info)
        if hid and provisional_title(info[1]) and self.grace_s > 0:
            self._watch.setdefault(hwnd, (self.clock() + self.grace_s, info[2]))
        return decision

    def poll(self) -> int:
        """Re-read the title of each recently hidden window: a protected title
        restores it (SW_SHOW) and ends the watch; a window that is gone, or whose
        grace elapsed, is dropped. Returns how many windows were restored."""
        now, restored = self.clock(), 0
        for hwnd, (until, owner_pid) in list(self._watch.items()):
            info = self.seams.window_info(hwnd)
            if not info or info[0] != CONSOLE_CLASS:
                del self._watch[hwnd]
                continue
            if protected_title(info[1]):
                del self._watch[hwnd]
                self.seams.show(hwnd)
                self.hidden = max(0, self.hidden - 1)
                self.restored += 1
                self._seen[(hwnd, owner_pid)] = "restore"
                self._log(self.state_dir, format_line(
                    "restore", Decision(False, "protected title appeared after hide"),
                    owner_pid=owner_pid, hwnd=hwnd, title=info[1]))
                restored += 1
            elif until <= now:
                del self._watch[hwnd]
        return restored

    def _act(self, hwnd, info) -> tuple[Decision, bool]:
        _cls, title, owner_pid = info
        created = getattr(self.seams, "created", None)
        decision = decide(owner_pid, self.seams.procs() or {}, title=title, created=created)
        action = "hide" if decision.hide and not self.dry_run else (
            "would-hide" if decision.hide else "keep")
        hid = False
        if decision.hide and not self.dry_run:
            if self.seams.hide(hwnd):
                self.hidden += 1
                hid = True
            else:
                action = "hide-failed"
        elif not decision.hide:
            self.kept += 1
        key = (hwnd, owner_pid)
        if self._seen.get(key) != action:            # a re-show of a hidden window is not news
            if len(self._seen) > 2048:
                self._seen.clear()
            self._seen[key] = action
            self._log(self.state_dir, format_line(action, decision, owner_pid=owner_pid,
                                                  hwnd=hwnd, title=title))
        return decision, hid


# --- the resident loop ---------------------------------------------------------------

#: ensure_running claims the pid file with the tick's pid, spawns the helper, then
#: adopts the launcher's pid. A helper that claims inside that window sees a live
#: stranger; a short bounded retry lets it observe the adoption instead of exiting.
CLAIM_ATTEMPTS = 4
CLAIM_RETRY_S = 0.5


def serve(settings, *, seams=None, dry_run: bool = False, pump=None, reload=None,
          clock=time.monotonic, out=print, sleep=time.sleep) -> int:
    """Claim the pid file, then pump window events until stopped (or the config
    switch goes off). `pump(on_show, tick)` is the Win32 message loop; tick() is
    polled about once a second and returns True to stop."""
    if seams is None:
        seams = default_seams()
    if seams is None:
        out("console-hider: no-op off Windows")
        return 0
    state_dir = Path(settings.state_dir)
    for attempt in range(CLAIM_ATTEMPTS):
        if claim(state_dir, os.getpid(), parent_pid=os.getppid()):
            break
        if attempt + 1 < CLAIM_ATTEMPTS:
            sleep(CLAIM_RETRY_S)
    else:
        out("console-hider: another helper holds the pid file; exiting")
        return 0
    hider = Hider(state_dir, seams, dry_run=dry_run)
    pump = pump or _pump
    reload = reload or (lambda: _reload_enabled())
    marks = {"beat": float("-inf"), "cfg": clock()}

    def tick() -> bool:
        hider.poll()
        now = clock()
        if now - marks["beat"] >= HEARTBEAT_EVERY_S:
            marks["beat"] = now
            write_heartbeat(state_dir, hider)
        if now - marks["cfg"] >= CONFIG_CHECK_EVERY_S:
            marks["cfg"] = now
            try:
                if reload() is False:
                    append_log(state_dir, f"{datetime.now().isoformat(timespec='seconds')} "
                                          "stop reason=[windows] hide_background_consoles is off")
                    return True
            except Exception:                                            # noqa: BLE001
                pass
        return False

    append_log(state_dir, f"{datetime.now().isoformat(timespec='seconds')} start pid={os.getpid()}"
                          + (" dry-run" if dry_run else ""))
    try:
        pump(hider.on_show, tick)
    except KeyboardInterrupt:
        pass
    finally:
        release(state_dir)
    return 0


def _reload_enabled() -> bool | None:
    """Re-read the config switch; None when the config cannot be read (keep running)."""
    try:
        from agentflow_loop import config
        return enabled(config.load())
    except Exception:                                                    # noqa: BLE001
        return None


def once(seams=None, out=print) -> list[Decision]:
    """`--once`: decide for every currently visible console window and print the
    verdicts without touching anything - the manual test path."""
    seams = seams or default_seams()
    if seams is None:
        out("console-hider: no-op off Windows")
        return []
    procs = seams.procs() or {}
    decisions = []
    for hwnd in seams.console_windows():
        info = seams.window_info(hwnd)
        if not info:
            continue
        decision = decide(info[2], procs, title=info[1], window_class=info[0],
                          created=getattr(seams, "created", None))
        decisions.append(decision)
        out(format_line("would-hide" if decision.hide else "keep", decision,
                        owner_pid=info[2], hwnd=hwnd, title=info[1]))
    if not decisions:
        out("console-hider: no visible console windows")
    return decisions


# --- the doctor row -------------------------------------------------------------------

def doctor_checks(settings, *, pid_alive=None, now=None) -> list[tuple[bool, str]]:
    """console hider: ok when disabled/off-Windows or alive with a fresh
    heartbeat. FAIL when a recorded helper crashed or hung (the tick restarts it);
    "not running" with no pid file is informational, so a fresh install reads green
    until the first tick has started it."""
    if os.name != "nt":
        return [(True, "console hider: n/a off Windows")]
    if not enabled(settings):
        return [(True, "console hider: disabled ([windows] hide_background_consoles = false)")]
    lv = read_liveness(settings.state_dir, pid_alive=pid_alive, now=now)
    age = "never" if lv.heartbeat_age_s is None else f"{int(lv.heartbeat_age_s)}s ago"
    if lv.alive and not lv.stale:
        return [(True, f"console hider: running (pid {lv.pid}), heartbeat {age}")]
    if lv.alive:
        return [(False, f"console hider: pid {lv.pid} alive but heartbeat stale ({age}); "
                        "the tick restarts a stale helper, or `agentflow console-hider`")]
    if lv.pid is not None:
        return [(False, f"console hider: pid {lv.pid} is gone - it crashed; the tick restarts "
                        "it, or `agentflow console-hider`")]
    return [(True, "console hider: not running (never started or exited cleanly) - the tick "
                   "starts it, or run `agentflow console-hider` / "
                   "`agentflow install-task console-hider --apply`")]


# --- the real Win32 seams -------------------------------------------------------------

def default_seams():
    """The Win32 readers/actions; None off Windows."""
    if os.name != "nt":
        return None
    from agentflow_loop import resource_sampler_io as rsio
    parent_map = rsio._win32_readers().parent_map
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.argtypes = [wintypes.HWND]

    def window_info(hwnd):
        try:
            if not user32.IsWindow(hwnd):
                return None
            cls = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, cls, 256)
            if cls.value != CONSOLE_CLASS:
                return (cls.value, "", 0)
            title = ctypes.create_unicode_buffer(512)
            user32.GetWindowTextW(hwnd, title, 512)
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            return (cls.value, title.value, int(pid.value))
        except Exception:                                                # noqa: BLE001
            return None

    def show(hwnd) -> bool:
        try:
            user32.ShowWindow(hwnd, 8)                                   # SW_SHOWNA: no focus steal
            return bool(user32.IsWindowVisible(hwnd))
        except Exception:                                                # noqa: BLE001
            return False

    def hide(hwnd) -> bool:
        try:
            user32.ShowWindow(hwnd, 0)                                   # SW_HIDE
            return not user32.IsWindowVisible(hwnd)
        except Exception:                                                # noqa: BLE001
            return False

    def console_windows():
        out: list[int] = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def _each(hwnd, _lparam):
            if user32.IsWindowVisible(hwnd):
                info = window_info(hwnd)
                if info and info[0] == CONSOLE_CLASS:
                    out.append(int(hwnd))
            return True

        user32.EnumWindows(_each, 0)
        return out

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4

    def created(pid):
        """Process creation time as a FILETIME integer; None when unreadable
        (then pid reuse cannot be checked and the dead-parent rule still applies)."""
        try:
            handle = kernel32.OpenProcess(0x1000, False, int(pid))   # QUERY_LIMITED_INFORMATION
            if not handle:
                return None
            try:
                times = [wintypes.FILETIME() for _ in range(4)]
                if not kernel32.GetProcessTimes(handle, *[ctypes.byref(t) for t in times]):
                    return None
                return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
            finally:
                kernel32.CloseHandle(handle)
        except Exception:                                                # noqa: BLE001
            return None

    def procs():
        try:
            return parent_map()
        except Exception:                                                # noqa: BLE001
            return {}

    return SimpleNamespace(window_info=window_info, procs=procs, hide=hide, show=show,
                           console_windows=console_windows, created=created)


def _pump(on_show, tick) -> None:
    """The WinEvent message loop: hook EVENT_OBJECT_SHOW out of context, deliver
    each top-level window show to on_show(hwnd), poll tick() about once a second."""
    EVENT_OBJECT_SHOW, WINEVENT_OUTOFCONTEXT, OBJID_WINDOW = 0x8002, 0x0000, 0
    QS_ALLINPUT, PM_REMOVE = 0x04FF, 0x0001
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    proc_type = ctypes.WINFUNCTYPE(None, wintypes.HANDLE, wintypes.DWORD, wintypes.HWND,
                                   wintypes.LONG, wintypes.LONG, wintypes.DWORD, wintypes.DWORD)
    user32.SetWinEventHook.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.HMODULE,
                                       proc_type, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD]
    user32.SetWinEventHook.restype = wintypes.HANDLE
    user32.UnhookWinEvent.argtypes = [wintypes.HANDLE]
    user32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                                    wintypes.UINT, wintypes.UINT, wintypes.UINT]
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.MsgWaitForMultipleObjects.argtypes = [wintypes.DWORD, ctypes.c_void_p, wintypes.BOOL,
                                                 wintypes.DWORD, wintypes.DWORD]

    def _callback(_hook, _event, hwnd, id_object, id_child, _thread, _time):
        if hwnd and id_object == OBJID_WINDOW and id_child == 0:
            try:
                on_show(int(hwnd))
            except Exception:                                            # noqa: BLE001
                pass

    callback = proc_type(_callback)                  # keep a reference for the hook's lifetime
    hook = user32.SetWinEventHook(EVENT_OBJECT_SHOW, EVENT_OBJECT_SHOW, None, callback,
                                  0, 0, WINEVENT_OUTOFCONTEXT)
    if not hook:
        raise OSError(f"SetWinEventHook failed ({ctypes.get_last_error()})")
    try:
        msg = wintypes.MSG()
        while not tick():
            user32.MsgWaitForMultipleObjects(0, None, False, 500, QS_ALLINPUT)
            while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
                user32.DispatchMessageW(ctypes.byref(msg))
    finally:
        user32.UnhookWinEvent(hook)
