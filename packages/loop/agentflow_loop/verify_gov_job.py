"""verify_gov_job: the thin Windows Job Object binding verify_gov actuates
through (Verify_Suite_Governor_Directive, P1).

Everything here is ctypes against kernel32, wrapped so a test can pass a fake
`k32` namespace and no real job is ever created in the suite. Every call is
fail-soft: a missing API (non-Windows, an old kernel, a denied assign) returns
False/None and the caller degrades to today's priority-only behaviour, never a
run failure.

CPU-rate mapping (JOBOBJECT_CPU_RATE_CONTROL_INFORMATION.CpuRate): CpuRate is
a share of ONE processor's cycles in units of 1/100 of a percent - 10,000 = all
of one logical processor, N * 10,000 = the whole machine on N logical
processors. cpu_rate_units() converts "at most X% of the whole machine" into
units: X * N * 100. The P1 live check compared Job Object CPU accounting
against the setting; a 25% cap on a 16-core box is CpuRate = 40,000.

Assigning the spawned root is enough for the whole tree: a process inside a
job cannot escape it (only a child whose parent launched it with
CREATE_BREAKAWAY_FROM_JOB could leave, and no launch flags here set it), so
cmd.exe -> uv -> pytest.exe -> pytest-xdist workers all land in the one job.
"""

from __future__ import annotations

import ctypes
import os
import threading
from ctypes import wintypes

PROCESS_SET_INFORMATION = 0x0200
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
REALTIME_PRIORITY_CLASS = 0x00000100
HIGH_PRIORITY_CLASS = 0x00000080
ABOVE_NORMAL_PRIORITY_CLASS = 0x00008000
NORMAL_PRIORITY_CLASS = 0x00000020
IDLE_PRIORITY_CLASS = 0x00000040
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000

# The operator-facing launch classes stay deliberately narrow: a verify may
# lower itself, never configure itself above normal. The wider constants below
# exist only so a ceiling can recognize and demote an escaped child.
PRIORITY_CLASSES = {"normal": NORMAL_PRIORITY_CLASS,
                    "below_normal": BELOW_NORMAL_PRIORITY_CLASS,
                    "idle": IDLE_PRIORITY_CLASS}

# Scheduling rank, not numeric constant order: IDLE's constant numerically
# sits inside the normal bands even though it is the weakest scheduling class.
_PRIORITY_RANKS = {IDLE_PRIORITY_CLASS: 1, BELOW_NORMAL_PRIORITY_CLASS: 2,
                   NORMAL_PRIORITY_CLASS: 3, ABOVE_NORMAL_PRIORITY_CLASS: 4,
                   HIGH_PRIORITY_CLASS: 5, REALTIME_PRIORITY_CLASS: 6}
_TREE_PRIORITY_LOCK = threading.RLock()

JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
JOB_OBJECT_CPU_RATE_CONTROL_ENABLE = 0x1
JOB_OBJECT_CPU_RATE_CONTROL_HARD_CAP = 0x4

# SetInformationJobObject's class selectors (JOBOBJECTINFOCLASS).
JobObjectExtendedLimitInformation = 9
JobObjectLimitViolationInformation = 13
JobObjectCpuRateControlInformation = 15


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD)]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [(name, ctypes.c_ulonglong) for name in
                ("ReadOperationCount", "WriteOperationCount",
                 "OtherOperationCount", "ReadTransferCount",
                 "WriteTransferCount", "OtherTransferCount")]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", _IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t)]


class _JOBOBJECT_CPU_RATE_CONTROL_INFORMATION(ctypes.Structure):
    _fields_ = [("ControlFlags", wintypes.DWORD), ("CpuRate", wintypes.DWORD)]


class _JOBOBJECT_LIMIT_VIOLATION_INFORMATION(ctypes.Structure):
    _fields_ = [("LimitFlags", wintypes.DWORD),
                ("ViolationLimitFlags", wintypes.DWORD),
                ("IoLimitBytes", ctypes.c_ulonglong),
                ("IoLimitBytesUsed", ctypes.c_ulonglong)]


def _k32():
    """kernel32 on Windows; None elsewhere - the POSIX no-op the seam
    documents (priority-only degrade, per the directive's gap row)."""
    if os.name != "nt":
        return None
    try:
        k32 = ctypes.windll.kernel32
        # HANDLE is pointer-width on 64-bit Windows; without these ctypes
        # prototypes OpenProcess's result can truncate to a signed int.
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.GetPriorityClass.argtypes = [wintypes.HANDLE]
        k32.GetPriorityClass.restype = wintypes.DWORD
        k32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.SetPriorityClass.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        return k32
    except Exception:                                                    # noqa: BLE001
        return None


def _priority_rank(priority_class) -> int:
    """Higher-is-faster scheduling rank; an unknown class reads as normal."""
    try:
        return _PRIORITY_RANKS.get(int(priority_class),
                                   _PRIORITY_RANKS[NORMAL_PRIORITY_CLASS])
    except (TypeError, ValueError):
        return _PRIORITY_RANKS[NORMAL_PRIORITY_CLASS]


def cpu_rate_units(machine_pct, cpus: int) -> int:
    """CpuRate units for "at most `machine_pct`% of the whole machine":
    pct x logical processors x 100 (10,000 units = one whole processor)."""
    pct = max(0.0, min(100.0, float(machine_pct)))
    return int(round(pct * max(1, int(cpus)) * 100))


class Job:
    """One suite's Job Object: `create` before spawn, `assign` right after,
    `set_cpu_cap`/`terminate` while it runs, `close` when the run ends.

    `ok` is True once a real job exists AND its process is assigned; every
    method is a no-op returning False when it is not - the "unjobbed" degrade
    the whole seam shares. `error` carries the first API failure's text for
    the one log line the caller is allowed to print.
    """

    def __init__(self, *, mem_limit_mb=0, k32=None, cpus=None):
        self._k32 = k32 if k32 is not None else _k32()
        self._cpus = int(cpus or os.cpu_count() or 1)
        self._mem_mb = int(mem_limit_mb or 0)
        self.handle = None
        self.ok = False
        self.error = ""

    def create(self) -> bool:
        """Open the job (and set its memory ceiling when configured) - before
        Popen so a failed create never stalls the suite's launch."""
        k32 = self._k32
        if k32 is None or self.handle is not None:
            return False
        try:
            handle = k32.CreateJobObjectW(None, None)
            if not handle:
                self.error = "CreateJobObjectW failed"
                return False
            self.handle = handle
            if self._mem_mb > 0 and not self._apply_mem_limit():
                self.error = f"could not set a {self._mem_mb} MB job memory limit"
                # the job exists - the CPU half of the seam stays live either way
            return True
        except Exception as exc:
            self.error = f"{type(exc).__name__}: {exc}"
            self.close()
            return False

    def _apply_mem_limit(self) -> bool:
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_PROCESS_MEMORY
        info.ProcessMemoryLimit = int(self._mem_mb) * 1024 * 1024
        try:
            return bool(self._k32.SetInformationJobObject(
                self.handle, JobObjectExtendedLimitInformation,
                ctypes.byref(info), ctypes.sizeof(info)))
        except Exception:                                                # noqa: BLE001
            return False

    def assign(self, proc) -> bool:
        """Job the spawned root; its children auto-associate (no
        CREATE_BREAKAWAY_FROM_JOB goes out), so the whole tree follows. An
        Assign failure (an already-jobbed process on Windows 7 would refuse;
        nested jobs have been allowed since 8) degrades the run to unjobbed -
        the priority class still does its work."""
        if self.handle is None:
            return False
        try:
            handle = getattr(proc, "_handle", None) or getattr(proc, "handle", None)
            ok = bool(self._k32.AssignProcessToJobObject(self.handle, handle))
            if not ok:
                self.error = self.error or "AssignProcessToJobObject failed"
            self.ok = ok
            return ok
        except Exception as exc:                                         # noqa: BLE001
            self.error = self.error or f"{type(exc).__name__}: {exc}"
            self.ok = False
            return False

    def set_cpu_cap(self, machine_pct) -> bool:
        """Adjust the job's hard CPU-rate ceiling to `machine_pct`% of the
        whole machine - the governor's actuator, live-adjustable through
        SetInformationJobObject (a new CpuRate takes effect for subsequent
        accounting periods, so posture changes do not need a respawn)."""
        if self.handle is None:
            return False
        try:
            info = _JOBOBJECT_CPU_RATE_CONTROL_INFORMATION()
            info.ControlFlags = (JOB_OBJECT_CPU_RATE_CONTROL_ENABLE
                                 | JOB_OBJECT_CPU_RATE_CONTROL_HARD_CAP)
            info.CpuRate = cpu_rate_units(machine_pct, self._cpus)
            return bool(self._k32.SetInformationJobObject(
                self.handle, JobObjectCpuRateControlInformation,
                ctypes.byref(info), ctypes.sizeof(info)))
        except Exception:                                                # noqa: BLE001
            return False

    def terminate(self, exit_code: int = 9) -> bool:
        """Kill every process in the job at once - the governor's kill; the
        tree's own taskkill fallback stays with procs when no job exists."""
        if self.handle is None:
            return False
        try:
            return bool(self._k32.TerminateJobObject(self.handle, int(exit_code)))
        except Exception:                                                # noqa: BLE001
            return False

    def violation_flags(self) -> int:
        """The job's ViolationLimitFlags bitmask (e.g. process-memory breach)
        or 0 when unreadable - read after the run for the mem-limit note."""
        if self.handle is None:
            return 0
        try:
            info = _JOBOBJECT_LIMIT_VIOLATION_INFORMATION()
            ok = self._k32.QueryInformationJobObject(
                self.handle, JobObjectLimitViolationInformation,
                ctypes.byref(info), ctypes.sizeof(info), None)
            return int(info.ViolationLimitFlags) if ok else 0
        except Exception:                                                # noqa: BLE001
            return 0

    def close(self) -> None:
        """Release the handle; never raises (the run's own cleanup already
        dealt with the tree - a closed job frees whatever remains inside)."""
        handle, self.handle = self.handle, None
        self.ok = False
        if handle is not None:
            try:
                self._k32.CloseHandle(handle)
            except Exception:                                            # noqa: BLE001
                pass


def set_tree_priority(pids, priority_class, *, k32=None, ceiling=False) -> int:
    """SetPriorityClass every live pid in the tree to `priority_class`; the
    count it managed. The governor's fallback actuator where Job Objects are
    absent (non-Windows, an API failure) - same intent, coarser grain: a new
    worker inherits its creator's class, so a tree walk only has to run when
    the target class changes.

    `ceiling=True` is the post-launch enforcement shape: only a member whose
    current class ranks ABOVE the target is demoted. A member already at or
    below the ceiling (notably IDLE under the governor) is left alone, so this
    mode can never raise a process's priority."""
    k32 = k32 if k32 is not None else _k32()
    if k32 is None:
        return 0
    try:
        target = int(priority_class)
    except (TypeError, ValueError):
        return 0
    access = PROCESS_SET_INFORMATION
    if ceiling:
        access |= PROCESS_QUERY_LIMITED_INFORMATION
    n = 0
    # Governor restore and ceiling enforcement both funnel through this one
    # actuator; serialize the read-then-set pass so they cannot interleave into
    # a raise (external tools can still race Windows, as any priority writer can).
    with _TREE_PRIORITY_LOCK:
        for pid in pids or ():
            try:
                handle = k32.OpenProcess(access, False, int(pid))
                if not handle:
                    continue
                try:
                    if ceiling:
                        try:
                            current = k32.GetPriorityClass(handle)
                        except Exception:                                # noqa: BLE001
                            continue
                        if not current or _priority_rank(current) <= _priority_rank(target):
                            continue
                    n += 1 if k32.SetPriorityClass(handle, target) else 0
                finally:
                    k32.CloseHandle(handle)
            except Exception:                                            # noqa: BLE001
                pass
    return n
