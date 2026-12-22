"""The exit record: ``<log>.exit.json`` beside each run's dispatch log.

A silent death (``process_died`` - 39 devin + 12 devin-tower + 12 devin-laptop
all-time, the #2 devin failure class on 2026-10-02) leaves no last words
because the dispatch log only holds what the child printed. Nothing recorded
the exit code, the exit instant, the peak working set or the machine's free
RAM at that moment - and none of it can be read after the fact: launch() is
fire-and-forget so the Popen handle dies with the dispatcher, and OpenProcess
on a dead, reaped pid fails. An exit code needs a handle held from BEFORE the
death.

exitwatch is that handle. One detached
``python -m directive_queue_mcp.exitwatch --pid N --log <path>`` per run,
spawned where a live pid is first known (service._dispatch after the spawn
check, service.nudge, and each of devin_cli_mcp.recover's resume legs). It
opens the process, waits on it, writes one JSON record and exits - never
kills, never holds a slot, never raises.

Windows reads the real story: OpenProcess(QUERY_LIMITED_INFORMATION |
SYNCHRONIZE), WaitForSingleObject, then GetExitCodeProcess + GetProcessTimes
(the true exit instant) + GetProcessMemoryInfo (PeakWorkingSetSize) on the
still-open handle. POSIX has no exit-code path for a non-child process, so
the watcher polls os.kill(pid, 0) and records the degraded shape - the
record's "note" says so.

An existing .exit.json is never overwritten: the write is exclusive-create,
so two watchers racing one log write exactly once. A missing file on a dead
run is its own signal class (the watcher never ran or died too). Because the
watcher already lives exactly as long as the dispatched tree, it also holds
the tree's below-normal priority ceiling and records how many scans/demotions
that enforcement made.
"""

from __future__ import annotations

import argparse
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

EXIT_SUFFIX = ".exit.json"
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SYNCHRONIZE = 0x00100000
_INFINITE = 0xFFFFFFFF
_STILL_ACTIVE = 259
POLL_SECONDS = 2.0
_POSIX_NOTE = "posix poll: no exit-code path for a non-child process"

#: The record's fields, all nullable. The module owns the shape (the same
#: seam death_classifier owns its record shape); open_error is what makes
#: "the watcher could not open the pid" distinguishable from "no watcher ran".
RECORD_FIELDS = ("pid", "watched_from", "exited_at", "exit_code",
                 "peak_working_set_mb", "free_ram_gb_at_death",
                 "log_bytes_at_death", "priority_scans", "priority_capped",
                 "open_error")


def exit_path(log_path) -> Path:
    """The record path a run's log maps to: ``<log>.exit.json``."""
    return Path(f"{log_path}{EXIT_SUFFIX}")


def load_exit(log_path) -> dict | None:
    """The parsed ``.exit.json`` beside log_path; None when absent or malformed."""
    if not log_path:
        return None
    try:
        data = json.loads(exit_path(log_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _code_text(code) -> str:
    """An exit code as the NTSTATUS-style hex the death reports quote (0xC0000017)."""
    try:
        return f"0x{int(code) & 0xFFFFFFFF:08X}"
    except (TypeError, ValueError):
        return str(code)


def describe(record: dict) -> str:
    """One evidence line for a Blocked/terminal note:
    'process exited 0xC0000017 at 02:55:31 (peak 6140 MB RSS, 1.9 GB RAM free)' -
    the pieces the record holds, omitted when it does not hold them."""
    if record.get("open_error"):
        return (f"exit watcher could not open pid {record.get('pid')} "
                f"({record['open_error']})")
    code = record.get("exit_code")
    head = f"process exited {_code_text(code)}" if code is not None else "process exited"
    at = str(record.get("exited_at") or "")
    if at:
        head += f" at {at.split('T')[-1]}"          # '02:55:31' from the ISO stamp
    inner = []
    peak = record.get("peak_working_set_mb")
    if peak is not None:
        inner.append(f"peak {int(peak)} MB RSS")
    free = record.get("free_ram_gb_at_death")
    if free is not None:
        inner.append(f"{float(free):.1f} GB RAM free")
    scans = record.get("priority_scans")
    if scans is not None:
        capped = int(record.get("priority_capped") or 0)
        inner.append(f"priority cap {capped} demoted/{int(scans)} scans")
    return f"{head} ({', '.join(inner)})" if inner else head


def evidence_line(log_path) -> str | None:
    """describe() of the run's ``.exit.json``; None when there is none."""
    record = load_exit(log_path)
    return describe(record) if record else None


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


def _filetime_iso(ft) -> str | None:
    """A FILETIME as a local ISO stamp (record_run's started convention)."""
    ticks = (ft.dwHighDateTime << 32) | ft.dwLowDateTime
    if not ticks:
        return None
    epoch = (ticks - 116444736000000000) / 10_000_000  # FILETIME epoch 1601 -> Unix 1970
    return datetime.fromtimestamp(epoch).isoformat(timespec="seconds")


def _win32():
    """The wait-and-read seam as plain callables so tests pass their own
    namespace - no real process control in tests. None off Windows so
    watch() takes the poll path there."""
    if os.name != "nt":
        return None
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    psapi.GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(_ProcessMemoryCounters), wintypes.DWORD]
    psapi.GetProcessMemoryInfo.restype = wintypes.BOOL

    def _open(pid: int):
        return kernel32.OpenProcess(
            _PROCESS_QUERY_LIMITED_INFORMATION | _SYNCHRONIZE, False, pid)

    def _exit_code(handle):
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return None
        return None if code.value == _STILL_ACTIVE else int(code.value)

    def _exit_at(handle) -> str | None:
        creation, exit_t, kernel_t, user_t = (wintypes.FILETIME() for _ in range(4))
        if not kernel32.GetProcessTimes(handle, ctypes.byref(creation), ctypes.byref(exit_t),
                                        ctypes.byref(kernel_t), ctypes.byref(user_t)):
            return None
        return _filetime_iso(exit_t)

    def _peak_mb(handle):
        counters = _ProcessMemoryCounters()
        counters.cb = ctypes.sizeof(counters)
        if not psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
            return None
        return round(counters.PeakWorkingSetSize / 1024**2)

    return SimpleNamespace(open=_open, wait=lambda h: kernel32.WaitForSingleObject(h, _INFINITE),
                           exit_code=_exit_code, exit_at=_exit_at, peak_mb=_peak_mb,
                           close=kernel32.CloseHandle, last_error=ctypes.get_last_error)


def _free_ram_gb() -> float | None:
    """free_ram_gb through agentflow_loop, lazy-guarded like every
    agentflow_loop read in this package; None when it cannot be measured."""
    try:
        from agentflow_loop import resources
        return round(float(resources.free_ram_gb()), 1)
    except Exception:                                                    # noqa: BLE001
        return None


def _log_bytes(log_path) -> int | None:
    try:
        return Path(log_path).stat().st_size
    except (OSError, TypeError, ValueError):
        return None


def _priority_enforcer():
    """The loop package's tree-priority ceiling for the watched dispatch, or
    None on a standalone/POSIX install. Lazy and fail-soft like the RAM read:
    exit evidence must never depend on the enforcement helper existing."""
    try:
        from agentflow_loop import priority_enforcer
        return priority_enforcer.enforcer_for("below_normal")
    except Exception:                                                    # noqa: BLE001
        return None


def _watch_win32(pid: int, record: dict, win32) -> None:
    if win32 is None:
        record["open_error"] = "no win32 seam on this platform"
        return
    handle = None
    try:
        handle = win32.open(pid)
        if not handle:
            record["open_error"] = f"OpenProcess failed (error {win32.last_error()})"
            return
        win32.wait(handle)
        record["exit_code"] = win32.exit_code(handle)
        record["exited_at"] = win32.exit_at(handle)
        record["peak_working_set_mb"] = win32.peak_mb(handle)
    finally:
        if handle:
            try:
                win32.close(handle)
            except Exception:                                            # noqa: BLE001
                pass


def _watch_posix(pid: int, record: dict, *, probe, sleep) -> None:
    while True:
        try:
            probe(pid)
        except OSError:
            break
        sleep(POLL_SECONDS)
    record["exited_at"] = datetime.now().isoformat(timespec="seconds")
    record["note"] = _POSIX_NOTE


def watch(pid: int, log_path, *, platform: str | None = None, win32=None,
          probe=None, sleep=None, free_ram=None,
          enforce_priority: bool = False) -> dict:
    """Wait for `pid` to end and return the exit record. Never raises: a
    probe failure leaves its fields None - a missing value is distinguishable
    from a missing read, and a crashed watcher still writes its record."""
    record = {key: None for key in RECORD_FIELDS}
    record["pid"] = int(pid)
    record["watched_from"] = datetime.now().isoformat(timespec="seconds")
    free_ram = free_ram or _free_ram_gb
    enforcer = None
    if enforce_priority and (platform or os.name) == "nt":
        enforcer = _priority_enforcer()
        if enforcer is not None:
            try:
                enforcer.start(int(pid))
            except Exception:                                            # noqa: BLE001
                enforcer = None
    try:
        if (platform or os.name) == "nt":
            _watch_win32(int(pid), record, win32 if win32 is not None else _win32())
        else:
            _watch_posix(int(pid), record,
                         probe=probe or (lambda p: os.kill(p, 0)),
                         sleep=sleep or time.sleep)
    except Exception:                                                    # noqa: BLE001
        pass                                      # a probe failure never kills the record
    if enforcer is not None:
        try:
            enforcer.finish()
            record["priority_scans"] = int(getattr(enforcer, "scans", 0))
            record["priority_capped"] = int(getattr(enforcer, "capped", 0))
        except Exception:                                                # noqa: BLE001
            pass
    try:
        record["free_ram_gb_at_death"] = free_ram()
    except Exception:                                                    # noqa: BLE001
        pass
    record["log_bytes_at_death"] = _log_bytes(log_path)
    return record


def write_record(log_path, record: dict) -> bool:
    """Write ``<log>.exit.json`` exclusive-create: an existing record is never
    overwritten, so a second watcher on the same log loses the race quietly."""
    try:
        path = exit_path(log_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "x", encoding="utf-8") as handle:
            handle.write(json.dumps(record, indent=1) + "\n")
        return True
    except (OSError, ValueError):
        return False


def spawn(pid: int, log_path, *, popen=None, python: str | None = None) -> bool:
    """Detach ``python -m directive_queue_mcp.exitwatch --pid N --log <path>``.

    Fire-and-forget like runner.launch: the watcher is its own process so it
    outlives the dispatcher and holds the pid open from before the death.
    False when the record already exists (nothing to watch for twice) or the
    spawn failed; never raises - a missing watcher must never stop a dispatch.
    """
    try:
        if exit_path(log_path).exists():
            return False
        argv = [python or sys.executable, "-m", "directive_queue_mcp.exitwatch",
                "--pid", str(pid), "--log", str(log_path)]
        kwargs: dict = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
                        "stderr": subprocess.DEVNULL, "close_fds": True}
        if os.name == "nt":
            # python.exe here may be uv's venv trampoline, which spawns the real
            # interpreter as a child; DETACHED_PROCESS leaves the trampoline with
            # no console, so that grandchild allocates a visible one.
            # CREATE_NO_WINDOW gives the trampoline an invisible console the
            # whole tree inherits (laptop 2026-10-09).
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        else:
            kwargs["start_new_session"] = True
        (popen or subprocess.Popen)(argv, **kwargs)
        return True
    except Exception:                                                    # noqa: BLE001
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="directive_queue_mcp.exitwatch")
    parser.add_argument("--pid", type=int, required=True)
    parser.add_argument("--log", required=True)
    args = parser.parse_args(argv)
    try:
        record = watch(args.pid, args.log, enforce_priority=True)
    except Exception:                                                    # noqa: BLE001
        record = {key: None for key in RECORD_FIELDS}
        record.update({"pid": args.pid,
                       "watched_from": datetime.now().isoformat(timespec="seconds"),
                       "open_error": "watcher crashed before any probe"})
    write_record(args.log, record)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
