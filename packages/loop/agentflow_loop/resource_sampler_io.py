"""resource_sampler's IO half (split under the 600-line ratchet, 2026-10-08).

Everything here talks to disk or the OS and nothing here knows about watching,
pricing or publishing:

- the ledger paths and the resource-runs.jsonl record read/write/dedupe,
- the live-sample files a running watch refreshes,
- the <log>.exit.json read a dead tree's outcome comes through,
- the OS process readers (Windows Toolhelp/psapi via ctypes, POSIX /proc) -
  stdlib only, the directive's no-psutil rule unchanged.

resource_sampler.py re-imports every name its callers use, so no caller or
monkeypatching test changed. Posture is the same as the parent module: a
raising read or an unwritable file is a partial record, never an exception.
"""

from __future__ import annotations

import ctypes
import json
import os
import time
from ctypes import wintypes
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

RUNS_FILENAME = "resource-runs.jsonl"
LIVE_DIRNAME = "resource-live"
WATCH_DIRNAME = "resource-watch"
#: The dedupe scan only looks back this far: a reused pid colliding with a
#: record older than the window is an acceptable miss - the race this guards
#: (tick's suspected line vs the watcher's final line) plays out in seconds.
_DEDUPE_TAIL = 200


def runs_path(state_dir) -> Path:
    return Path(state_dir) / RUNS_FILENAME


def _live_dir(state_dir) -> Path:
    return Path(state_dir) / LIVE_DIRNAME


def _watch_dir(state_dir) -> Path:
    return Path(state_dir) / WATCH_DIRNAME


def _live_path(state_dir, key) -> Path:
    return _live_dir(state_dir) / f"{key}.json"


def stop_path(state_dir, lease_id) -> Path:
    """The stop file agent-release leaves for a lease's watcher."""
    return _watch_dir(state_dir) / f"{lease_id}.stop"


def _iso(at) -> str:
    try:
        return at.isoformat(timespec="seconds")
    except AttributeError:
        return str(at)


def _parse(ts) -> datetime | None:
    try:
        return datetime.fromisoformat(str(ts))
    except (TypeError, ValueError):
        return None


# --- the record --------------------------------------------------------------

def record(*, at, agent_kind, repo, file, pid, rss_series, cpu_series,
           seconds, exit, workers=None, peak_worker_mb=None, samples=0,
           extra=None) -> dict:
    """The one-line record shape, pure: the directive's fields in order plus the
    optional telemetry keys. Series already in MB / CPU%."""
    rss = [float(v) for v in rss_series]
    cpu = [float(v) for v in cpu_series]
    out = {"at": _iso(at), "agent_kind": agent_kind, "repo": repo, "file": file,
           "pid": int(pid),
           "peak_mb": round(max(rss), 1) if rss else 0.0,
           "mean_mb": round(sum(rss) / len(rss), 1) if rss else 0.0,
           "peak_cpu": round(max(cpu), 1) if cpu else 0.0,
           "mean_cpu": round(sum(cpu) / len(cpu), 1) if cpu else 0.0,
           "seconds": round(float(seconds), 1), "exit": exit,
           "samples": int(samples)}
    if workers is not None:
        out["workers"] = int(workers)
    if peak_worker_mb is not None:
        out["peak_worker_mb"] = round(float(peak_worker_mb), 1)
    if extra:
        out.update(extra)
    return out


def read_records(path) -> list[dict]:
    """Every dict line of the ledger, oldest first; a missing/garbled file or
    line is skipped - readers never fail on telemetry."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _same_run(rec: dict, *, pid, agent_kind=None, repo=None, file=None) -> bool:
    return (rec.get("pid") == pid and rec.get("repo") == repo
            and rec.get("file") == file
            and (agent_kind is None or rec.get("agent_kind") == agent_kind))


def append(path, rec: dict) -> bool:
    """Append ONE JSON line; False on any write failure (evidence, never a
    gate). A record for the same (pid, agent_kind, repo, file) is never written
    twice within the dedupe window: the tick's suspected line and the watcher's
    own final line race each other - whichever lands first is the run's record."""
    try:
        path = Path(path)
        for old in read_records(path)[-_DEDUPE_TAIL:]:
            if _same_run(old, pid=rec.get("pid"), agent_kind=rec.get("agent_kind"),
                         repo=rec.get("repo"), file=rec.get("file")):
                return False
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(rec) + "\n")
        return True
    except (OSError, ValueError):
        return False


# --- the live-sample file and the exit record ----------------------------------

def _write_live(path: Path, doc: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(doc), encoding="utf-8")
    except (OSError, ValueError):
        pass


def _read_live(path: Path) -> dict | None:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _exit_code(log_path, *, poll_s: float = 1.0, sleeper=None) -> int | None:
    """The run's exit code when exitwatch produced one; a short grace poll
    first so a code written between the pid's death and this read isn't misread
    as a kill. None = no exit record (the suspicious case)."""
    if not log_path:
        return None
    try:
        from directive_queue_mcp import exitwatch
    except Exception:                                                    # noqa: BLE001
        return None
    sleep = sleeper or time.sleep
    deadline = time.monotonic() + max(0.0, float(poll_s))
    while True:
        try:
            rec = exitwatch.load_exit(log_path)
        except Exception:                                                # noqa: BLE001
            rec = None
        if rec is not None and rec.get("exit_code") is not None:
            try:
                return int(rec["exit_code"])
            except (TypeError, ValueError):
                return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        sleep(min(0.25, remaining))


# --- the OS readers ----------------------------------------------------------
#
# The three seams every sample uses: tree_pids(root) -> [pids], rss_mb(pid),
# cpu_seconds(pid) -> cumulative CPU seconds (None when unmeasurable). A fourth,
# parent_map(), backs session_root_pid and stays off the hot path.

def _win32_readers() -> SimpleNamespace:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE,
                                         ctypes.POINTER(_PROCESSENTRY32W)]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE,
                                        ctypes.POINTER(_PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [
        ctypes.POINTER(wintypes.FILETIME)] * 4
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    psapi.GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(_ProcessMemoryCounters), wintypes.DWORD]
    psapi.GetProcessMemoryInfo.restype = wintypes.BOOL

    def _proc_map() -> dict:
        snap = kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
        if not snap or snap == wintypes.HANDLE(-1).value:
            return {}
        out = {}
        try:
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(entry)
            ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                out[int(entry.th32ProcessID)] = (
                    int(entry.th32ParentProcessID), entry.szExeFile)
                ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
        finally:
            kernel32.CloseHandle(snap)
        return out

    def _rss_mb(pid: int) -> float | None:
        handle = kernel32.OpenProcess(_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return None
        try:
            counters = _ProcessMemoryCounters()
            counters.cb = ctypes.sizeof(counters)
            if not psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters),
                                              counters.cb):
                return None
            return counters.WorkingSetSize / 1024**2
        finally:
            kernel32.CloseHandle(handle)

    def _cpu_seconds(pid: int) -> float | None:
        handle = kernel32.OpenProcess(_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return None
        try:
            creation, exit_t, kernel_t, user_t = (wintypes.FILETIME()
                                                  for _ in range(4))
            if not kernel32.GetProcessTimes(handle, ctypes.byref(creation),
                                            ctypes.byref(exit_t),
                                            ctypes.byref(kernel_t),
                                            ctypes.byref(user_t)):
                return None
            ticks = lambda ft: (ft.dwHighDateTime << 32) | ft.dwLowDateTime
            return (ticks(kernel_t) + ticks(user_t)) / 10_000_000
        finally:
            kernel32.CloseHandle(handle)

    return SimpleNamespace(tree_pids=_tree_pids(_proc_map), rss_mb=_rss_mb,
                           cpu_seconds=_cpu_seconds, parent_map=_proc_map)


def _proc_readers(root: str = "/proc") -> SimpleNamespace:
    def _stat(pid: int) -> tuple[str, list[str]] | None:
        try:
            text = Path(root, str(int(pid)), "stat").read_text()
            left, right = text.index("("), text.rindex(")")
            return text[left + 1:right], text[right + 2:].split()
        except (OSError, ValueError):
            return None

    def _proc_map() -> dict:
        out = {}
        try:
            names = os.listdir(root)
        except OSError:
            return out
        for entry in names:
            if not entry.isdigit():
                continue
            stat = _stat(int(entry))
            if stat is None:
                continue
            name, fields = stat
            try:
                out[int(entry)] = (int(fields[1]), name)   # fields[0]=state(3), [1]=ppid(4)
            except (IndexError, ValueError):
                continue
        return out

    def _rss_mb(pid: int) -> float | None:
        try:
            for line in Path(root, str(int(pid)), "status").read_text().splitlines():
                if line.startswith("VmRSS:"):
                    return float(line.split()[1]) / 1024    # kB -> MB
        except (OSError, ValueError, IndexError):
            pass
        return None

    def _cpu_seconds(pid: int) -> float | None:
        stat = _stat(int(pid))
        if stat is None:
            return None
        _, fields = stat
        try:
            ticks = float(fields[11]) + float(fields[12])  # utime(14), stime(15)
            return ticks / os.sysconf("SC_CLK_TCK")
        except (IndexError, ValueError, OSError):
            return None

    return SimpleNamespace(tree_pids=_tree_pids(_proc_map), rss_mb=_rss_mb,
                           cpu_seconds=_cpu_seconds, parent_map=_proc_map)


def _tree_pids(proc_map):
    """tree_pids(root): the root plus every descendant, off one snapshot; []
    when the root itself is gone (the death read every caller keys on)."""
    def tree_pids(pid: int) -> list[int]:
        pmap = proc_map()
        pid = int(pid)
        if pid not in pmap:
            return []
        kids = {}
        for child, (ppid, _name) in pmap.items():
            kids.setdefault(ppid, []).append(child)
        # Windows keeps a dead parent's pid on its children, so a reused pid
        # can close a loop in the map: each pid is walked once.
        out, seen = [pid], {pid}
        for cur in out:                          # out grows as it is walked
            for child in kids.get(cur, ()):
                if child not in seen:
                    seen.add(child)
                    out.append(child)
        return out
    return tree_pids


def default_readers() -> SimpleNamespace:
    return _win32_readers() if os.name == "nt" else _proc_readers()


def session_root_pid(pid: int, *, parent_map=None) -> int:
    """The Claude session root above `pid`: the highest ancestor whose process
    name contains 'claude' (agent-start hooks sample the session's whole tree so
    a subagent's work reads on the same ledger as a dispatch). `pid` itself when
    no ancestor qualifies or the map cannot be read - fail-soft, like every
    reader here."""
    try:
        pmap = (parent_map or default_readers().parent_map)()
        cur, best, seen = int(pid), int(pid), set()
        while cur and cur not in seen:
            seen.add(cur)
            ppid, name = pmap.get(cur, (0, ""))
            if "claude" in str(name).lower():
                best = cur
            if not ppid or ppid == cur:
                break
            cur = int(ppid)
        return best
    except Exception:                                                    # noqa: BLE001
        return int(pid)


# --- win32 constants and structs ------------------------------------------------
#
# Kept at module bottom, off the read path: only _win32_readers touches them.

_TH32CS_SNAPPROCESS = 0x00000002
_QUERY_LIMITED_INFORMATION = 0x1000
_PROCESS_QUERY_INFORMATION = 0x0400


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * 260)]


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
