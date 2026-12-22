"""machine_sampler's IO half - every OS read the machine sampler needs,
behind one `seams` namespace (Machine_Sampler_Directive, part A of
docs/specs/2026-10-11-machine-resource-profile.md).

The seams:

- snapshot():          {pid: {"ppid", "exe_base", "path", "rss_mb",
                       "cpu_time_ms"}} - the whole process table in one
                       toolhelp//proc pass (reuses resource_sampler_io's
                       readers; do not copy them). rss/cpu/path come back
                       None - the sampler fills them only for the pids it
                       actually needs.
- proc_stats(pid):     {"rss_mb", "cpu_ms"} for ONE pid - the sampler opens
                       only pids whose exe maps to a non-"other" category.
- exe_path(pid):       the full image path for ONE pid, used in memory for
                       the [power] game_dirs category check, then discarded.
                       A path is NEVER written anywhere.
- mem_totals():        (ram_total_mb, ram_free_mb).
- system_times():      (idle, total) kernel counters - the machine-wide CPU%
                       delta between cycles (any unit; only the ratio is read).
- chrome_windows(pids): the COUNT of visible top-level Chrome windows owned
                       by the given pid set (EnumWindows + IsWindowVisible +
                       GetClassNameW == "Chrome_WidgetWin_1" +
                       GetWindowThreadProcessId; NEVER GetWindowText).
- chrome_cmdlines():   {pid: command_line} for chrome.exe only - read at most
                       every 10th cycle, parsed for allow-listed tokens in
                       memory, then dropped. Never stored.
- gpu():               {"util", "vram_mb"} from one nvidia-smi call, only
                       when the binary is on PATH (the games.py guard).

ctypes + stdlib only - the repo's standing no-psutil rule. Every reader
fails soft: a missing or unreadable probe returns None/{}, never an
exception.
"""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import subprocess
import time
from ctypes import wintypes
from types import SimpleNamespace

from agentflow_loop import device_power, resource_sampler_io

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
_CHROME_CLASS = "Chrome_WidgetWin_1"
_GW_OWNER = 4


def _snapshot_for(readers):
    """The all-process pass: pid -> {ppid, exe_base, path, rss_mb,
    cpu_time_ms} with the expensive fields left None for the sampler to fill
    selectively. Fail-soft like every reader here: {} when the process table
    cannot be read."""
    def snapshot():
        try:
            pmap = readers.parent_map() or {}
        except Exception:                                                # noqa: BLE001
            return {}
        return {int(pid): {"ppid": int(ppid), "exe_base": str(name),
                           "path": None, "rss_mb": None, "cpu_time_ms": None}
                for pid, (ppid, name) in pmap.items()}
    return snapshot


def _proc_stats_for(readers):
    """One pid's memory and cumulative CPU, through the same per-pid readers
    the run sampler uses (rss_mb / cpu_seconds -> cpu_ms). Missing values stay
    None - the sampler treats them as unmeasured, not zero."""
    def proc_stats(pid):
        out = {"rss_mb": None, "cpu_ms": None}
        try:
            rss = readers.rss_mb(int(pid))
            if rss is not None:
                out["rss_mb"] = float(rss)
        except Exception:                                                # noqa: BLE001
            pass
        try:
            cpu = readers.cpu_seconds(int(pid))
            if cpu is not None:
                out["cpu_ms"] = float(cpu) * 1000.0
        except Exception:                                                # noqa: BLE001
            pass
        return out
    return proc_stats


def _exe_path(pid):
    """The full image path of one pid - in-memory input to the game_dirs
    category check only. QueryFullProcessImageNameW works under
    PROCESS_QUERY_LIMITED_INFORMATION (the access the existing sampler
    already holds); POSIX reads /proc/<pid>/exe. None when unreadable."""
    try:
        if os.name == "nt":
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(
                resource_sampler_io._QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return None
            try:
                buf = ctypes.create_unicode_buffer(4096)
                size = wintypes.DWORD(len(buf))
                if not kernel32.QueryFullProcessImageNameW(
                        handle, 0, buf, ctypes.byref(size)):
                    return None
                return str(buf.value)
            finally:
                kernel32.CloseHandle(handle)
        return os.readlink("/proc/" + str(int(pid)) + "/exe")
    except Exception:                                                    # noqa: BLE001
        return None


class _MemoryStatus(ctypes.Structure):
    _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]


def _mem_totals():
    """(ram_total_mb, ram_free_mb); None when the OS cannot say."""
    try:
        if os.name == "nt":
            status = _MemoryStatus()
            status.dwLength = ctypes.sizeof(_MemoryStatus)
            if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return None
            return (status.ullTotalPhys / 1024**2, status.ullAvailPhys / 1024**2)
        total = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") / 1024**2
        free = os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") / 1024**2
        return (total, free)
    except Exception:                                                    # noqa: BLE001
        return None


def _system_times():
    """(idle, total) kernel CPU counters in any unit - only the delta ratio
    between two reads is meaningful. GetSystemTimes on Windows (its kernel
    counter already includes idle); the /proc/stat cpu line elsewhere."""
    try:
        if os.name == "nt":
            idle, kernel, user = (ctypes.c_ulonglong() for _ in range(3))
            k32 = ctypes.windll.kernel32
            if not k32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel),
                                      ctypes.byref(user)):
                return None
            return (int(idle.value), int(kernel.value) + int(user.value))
        parts = (open("/proc/stat").readline().split()[1:])               # noqa: SIM115
        values = [int(v) for v in parts[:8]]
        idle = values[3] + (values[4] if len(values) > 4 else 0)
        return (idle, sum(values))
    except Exception:                                                    # noqa: BLE001
        return None


def _chrome_windows(chrome_pids):
    """The count of visible top-level Chrome windows owned by `chrome_pids` -
    EnumWindows + IsWindowVisible, owner-window-less, class
    "Chrome_WidgetWin_1", pid in the set. GetWindowText is never called: a
    count is all the profile needs. None off Windows or on any failure -
    "could not look" must never read as zero windows."""
    if os.name != "nt":
        return None
    try:
        wanted = {int(p) for p in chrome_pids}
        user32 = ctypes.windll.user32
        buf = ctypes.create_unicode_buffer(256)
        count = 0

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def _each(hwnd, _lparam):
            nonlocal count
            if not user32.IsWindowVisible(hwnd):
                return True
            if user32.GetWindow(hwnd, _GW_OWNER):
                return True
            if not user32.GetClassNameW(hwnd, buf, len(buf)):
                return True
            if buf.value != _CHROME_CLASS:
                return True
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if int(pid.value) in wanted:
                count += 1
            return True

        if not user32.EnumWindows(_each, 0):
            return None
        return count
    except Exception:                                                    # noqa: BLE001
        return None


def _chrome_cmdlines():
    """{pid: command_line} for chrome.exe, via the same
    Get-CimInstance Win32_Process pattern the watchdog's readers use -
    re-implemented here so this work does not depend on PR #773. The text
    exists only in memory: machine_scrub.chrome_flags reduces it to an
    allow-listed --type= value plus two booleans, then it is dropped. None
    when the query cannot run - unknown is never "not automation"."""
    if os.name != "nt":
        return None
    script = ("Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
              "Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress")
    try:
        done = subprocess.run(["powershell", "-NoProfile", "-NonInteractive",
                               "-Command", script],
                              capture_output=True, text=True, timeout=30,
                              stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
        if done.returncode != 0 or not done.stdout.strip():
            return None
        data = json.loads(done.stdout)
        if isinstance(data, dict):
            data = [data]
        return {int(r["ProcessId"]): str(r.get("CommandLine") or "")
                for r in data if isinstance(r, dict)}
    except Exception:                                                    # noqa: BLE001
        return None


def _gpu():
    """{"util", "vram_mb"} from one nvidia-smi call - system-wide numbers (the
    cheap probe the spec chose; there is no cheap per-process GPU read on
    Windows). None when the binary is off PATH, the call fails, or the output
    does not parse - the games.py posture."""
    if not device_power.gpu_probe_allowed():
        return None
    if shutil.which("nvidia-smi") is None:
        return None
    try:
        done = subprocess.run(
            ["nvidia-smi", "--query-gpu=utilization.gpu,memory.used",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5,
            stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0 or not done.stdout.strip():
        return None
    try:
        util_s, vram_s = done.stdout.splitlines()[0].split(",", 1)
        return {"util": float(util_s.strip()), "vram_mb": float(vram_s.strip())}
    except (IndexError, ValueError):
        return None


def default_seams() -> SimpleNamespace:
    """The real seams. The process snapshot reuses
    resource_sampler_io.default_readers() (toolhelp on Windows, /proc
    elsewhere) - import and wrap, never copy."""
    readers = resource_sampler_io.default_readers()
    return SimpleNamespace(snapshot=_snapshot_for(readers),
                           proc_stats=_proc_stats_for(readers),
                           exe_path=_exe_path,
                           mem_totals=_mem_totals,
                           system_times=_system_times,
                           chrome_windows=_chrome_windows,
                           chrome_cmdlines=_chrome_cmdlines,
                           gpu=_gpu,
                           gpu_probe_allowed=device_power.gpu_probe_allowed,
                           clock=time.monotonic)
