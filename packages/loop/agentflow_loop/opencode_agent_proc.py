"""The subprocess seam for the OpenCode agent lane: one process tree, hard deadline.

`subprocess.run(timeout=...)` kills only the direct child and, on Windows, then blocks
in `communicate()` until every grandchild holding the pipe exits. This runner instead
puts the child in a kill-on-close Job Object (Windows) or its own session (POSIX),
reads stdout/stderr on daemon threads into bounded buffers, and abandons the reads at
the deadline, so a run returns within `timeout_s` plus a short grace period and no
descendant is left running.
"""

from __future__ import annotations

import os
import subprocess
import threading
import time
from collections import deque
from types import SimpleNamespace

# Per stream. Large enough for a whole run, bounded so a runaway child cannot take the
# machine's memory; a dropped head is marked, never silent.
BUFFER_CHARS = 2_000_000
TRUNCATED = "[earlier output dropped]\n"
GRACE_S = 3.0
KILL_ON_JOB_CLOSE = 0x2000
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000


class _Tail:
    """Keeps only the last BUFFER_CHARS characters of a stream."""

    def __init__(self):
        self._chunks = deque()
        self._size = 0
        self._dropped = False
        self._lock = threading.Lock()

    def add(self, text: str) -> None:
        with self._lock:
            self._chunks.append(text)
            self._size += len(text)
            while self._size - len(self._chunks[0]) >= BUFFER_CHARS:
                self._size -= len(self._chunks.popleft())
                self._dropped = True

    def text(self) -> str:
        with self._lock:
            text = "".join(self._chunks)
            if self._dropped or len(text) > BUFFER_CHARS:
                return TRUNCATED + text[-(BUFFER_CHARS - len(TRUNCATED)):]
            return text


def _drain(stream, tail: _Tail) -> None:
    try:
        for line in iter(stream.readline, ""):
            tail.add(line)
    except (OSError, ValueError):
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass


def _make_job():
    """A Windows Job Object that kills every member when its handle closes, or None."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class IoCounters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_ulonglong) for name in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class Basic(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                        ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD),
                        ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t),
                        ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t),
                        ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class Extended(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", Basic), ("IoInfo", IoCounters),
                        ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                                ctypes.c_void_p, wintypes.DWORD]
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        job = k32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = Extended()
        info.BasicLimitInformation.LimitFlags = KILL_ON_JOB_CLOSE
        if not k32.SetInformationJobObject(job, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                                           ctypes.byref(info), ctypes.sizeof(info)):
            k32.CloseHandle(job)
            return None
        return SimpleNamespace(handle=job, k32=k32)
    except Exception:                                                    # noqa: BLE001
        return None


def _job_add(job, proc) -> bool:
    try:
        return bool(job.k32.AssignProcessToJobObject(job.handle, int(proc._handle)))
    except Exception:                                                    # noqa: BLE001
        return False


def _job_close(job) -> None:
    if job is not None:
        try:
            job.k32.CloseHandle(job.handle)
        except Exception:                                                # noqa: BLE001
            pass


def _kill_tree(proc, job) -> None:
    """Kill the child and every descendant; never raises."""
    _job_close(job)
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                           capture_output=True, timeout=10, shell=False,
                           creationflags=CREATE_NO_WINDOW)
        else:
            import signal
            os.killpg(proc.pid, signal.SIGKILL)
    except Exception:                                                    # noqa: BLE001
        pass
    try:
        proc.kill()
    except OSError:
        pass


def default_runner(argv, env, cwd, timeout_s):
    """Run one command to completion or the hard deadline; no shell, bounded output."""
    flags = CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW if os.name == "nt" else 0
    popen_kwargs = {} if os.name == "nt" else {"start_new_session": True}
    job = _make_job()
    proc = subprocess.Popen(argv, env=env, cwd=cwd, shell=False, text=True,
                            encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            creationflags=flags, **popen_kwargs)
    if job is not None and not _job_add(job, proc):
        _job_close(job)
        job = None
    out, err = _Tail(), _Tail()
    threads = [threading.Thread(target=_drain, args=(proc.stdout, out), daemon=True),
               threading.Thread(target=_drain, args=(proc.stderr, err), daemon=True)]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + float(timeout_s)
    try:
        while proc.poll() is None:
            if time.monotonic() >= deadline:
                _kill_tree(proc, job)
                job = None
                _join(threads)
                raise subprocess.TimeoutExpired(argv, timeout_s, output=out.text(),
                                                stderr=err.text())
            time.sleep(0.05)
    except BaseException:
        if proc.poll() is None:
            _kill_tree(proc, job)
            job = None
        raise
    # The child exited; closing the job (kill-on-close) frees any pipe-holding grandchild.
    _job_close(job)
    if os.name != "nt":
        try:
            import signal
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
    _join(threads)
    return SimpleNamespace(returncode=proc.returncode, stdout=out.text(), stderr=err.text())


def _join(threads) -> None:
    end = time.monotonic() + GRACE_S
    for thread in threads:
        thread.join(max(0.0, end - time.monotonic()))
