"""Opt-in pytest process metrics for suite before/after evidence.

Loaded with ``-p directive_queue_mcp.testing_metrics`` and enabled by
``--metrics-json PATH``. Every pytest process appends one JSON line for itself:
serial runs write one line, xdist workers and controllers write their own
lines, and shard children write theirs. The line carries wall seconds, CPU
seconds, peak working-set MB, the pytest counts visible to that process and a
role so aggregation can avoid double-counting xdist/shard children.

No psutil: Windows uses GetProcessMemoryInfo through ctypes, POSIX uses
resource.getrusage. This is measurement machinery only - a write or OS read
failure never changes the test outcome.
"""

from __future__ import annotations

import ctypes
import json
import os
import sys
import time
from ctypes import wintypes
from pathlib import Path

_KEYS = ("failed", "passed", "skipped", "error", "xfailed", "xpassed")


def pytest_addoption(parser):
    group = parser.getgroup("metrics", "pytest process metrics")
    group.addoption("--metrics-json", default="",
                    help="append one process-metrics JSON line per pytest process")


def pytest_configure(config):
    config._metrics_started = (time.monotonic(), os.times())


def _cpu_delta(start, end, *, include_children: bool) -> float:
    cpu = (end.user - start.user) + (end.system - start.system)
    if include_children:
        cpu += (end.children_user - start.children_user)
        cpu += (end.children_system - start.children_system)
    return round(max(0.0, cpu), 2)


class _ProcessMemoryCounters(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t)]


def _peak_mb() -> float:
    """This process's peak RSS/working set in MB, best-effort and stdlib-only."""
    try:
        if os.name == "nt":
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            psapi = ctypes.WinDLL("psapi", use_last_error=True)
            kernel32.GetCurrentProcess.restype = wintypes.HANDLE
            psapi.GetProcessMemoryInfo.argtypes = [
                wintypes.HANDLE, ctypes.POINTER(_ProcessMemoryCounters), wintypes.DWORD]
            psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
            counters = _ProcessMemoryCounters()
            counters.cb = ctypes.sizeof(counters)
            if not psapi.GetProcessMemoryInfo(
                    kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
                return 0.0
            return round(counters.PeakWorkingSetSize / 1024**2, 1)
        import resource
        peak = float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        if sys.platform == "darwin":
            return round(peak / 1024**2, 1)
        return round(peak / 1024, 1)
    except Exception:                                                    # noqa: BLE001
        return 0.0


def _role(config) -> str:
    if getattr(config, "workerinput", None) is not None:
        return "xdist-worker"
    shard_index = getattr(config.option, "shard_index", None)
    shards = int(getattr(config.option, "shards", 0) or 0)
    if shard_index is not None:
        return "shard-child"
    if shards > 1:
        return "shard-driver"
    if getattr(config.option, "numprocesses", None):
        return "xdist-controller"
    return "serial"


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while len(view):
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("metrics write made no progress")
        view = view[written:]


def _append_line(path: Path, rec: dict) -> None:
    """Append one line under a cross-process lock. Windows does not promise
    atomic O_APPEND writes, and shard/xdist workers finish together."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(rec, sort_keys=True) + "\n").encode("utf-8")
    lock_fd = os.open(str(path) + ".lock", os.O_CREAT | os.O_RDWR)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock_fd, msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_APPEND | os.O_WRONLY)
            try:
                _write_all(fd, data)
            finally:
                os.close(fd)
        finally:
            if os.name == "nt":
                os.lseek(lock_fd, 0, os.SEEK_SET)
                msvcrt.locking(lock_fd, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        os.close(lock_fd)


def pytest_sessionfinish(session, exitstatus):
    path = session.config.getoption("metrics_json", "") or ""
    if not path:
        return
    try:
        start_clock, start_times = getattr(
            session.config, "_metrics_started", (time.monotonic(), os.times()))
        role = _role(session.config)
        include_children = role not in ("xdist-controller", "shard-driver")
        tr = session.config.pluginmanager.get_plugin("terminalreporter")
        stats = getattr(tr, "stats", {}) if tr else {}
        workerinput = getattr(session.config, "workerinput", None) or {}
        rec = {
            "at": time.time(), "pid": os.getpid(), "role": role,
            "workerid": workerinput.get("workerid", ""),
            "shard_index": getattr(session.config.option, "shard_index", None),
            "wall_seconds": round(max(0.0, time.monotonic() - start_clock), 2),
            "cpu_seconds": _cpu_delta(start_times, os.times(),
                                      include_children=include_children),
            "peak_mb": _peak_mb(),
            "collected": int(getattr(session, "testscollected", 0) or 0),
            "exit": int(exitstatus),
        }
        rec.update({k: len(stats.get(k, ())) for k in _KEYS})
        _append_line(Path(path), rec)
    except Exception:                                                    # noqa: BLE001
        return


pytest_sessionfinish.trylast = True
