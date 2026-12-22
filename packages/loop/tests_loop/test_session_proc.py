"""Process-ancestry tests through fake kernel32 seams: no real process table,
no real OpenProcess handle, and no dependence on the host being Windows."""

import ctypes
from ctypes import wintypes

import pytest

from agentflow_loop import session_proc


class ENTRY(ctypes.Structure):
    """Mirror of the local PROCESSENTRY32W layout in session_proc._snapshot."""

    _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
                ("szExeFile", ctypes.c_wchar * 260)]


def _write_process_entry(ref, row):
    pid, ppid, exe = row
    entry = ctypes.cast(ref, ctypes.POINTER(ENTRY)).contents
    ctypes.memset(ctypes.addressof(entry), 0, ctypes.sizeof(entry))
    entry.dwSize = ctypes.sizeof(entry)
    entry.th32ProcessID = pid
    entry.th32ParentProcessID = ppid
    # c_wchar is 2 bytes on Windows but 4 on Linux - assigning the str lets
    # ctypes size it per platform instead of hand-writing UTF-16 bytes.
    entry.szExeFile = exe


class SnapshotK32:
    """Toolhelp32 as a recording fake. Process32FirstW/NextW must be function
    attributes, not bound methods: _snapshot assigns their argtypes."""

    def __init__(self, rows=(), snapshot=0x1234):
        self.rows = list(rows)
        self.snapshot = snapshot
        self.closed = []
        self.index = -1

        def first(snap, ref):
            if not self.rows:
                return False
            self.index = 0
            _write_process_entry(ref, self.rows[0])
            return True

        def next_(snap, ref):
            self.index += 1
            if self.index >= len(self.rows):
                return False
            _write_process_entry(ref, self.rows[self.index])
            return True

        self.Process32FirstW = first
        self.Process32NextW = next_

    def CreateToolhelp32Snapshot(self, flags, pid):
        return self.snapshot

    def CloseHandle(self, handle):
        self.closed.append(handle)
        return True


class DetailsK32:
    """The three process-detail calls as a recording fake."""

    def __init__(self, handle=0x5678, path="C:\\Windows\\explorer.exe",
                 query_ok=True, times_ok=True, ticks=0):
        self.handle = handle
        self.path = path
        self.query_ok = query_ok
        self.times_ok = times_ok
        self.ticks = ticks
        self.opened = []
        self.closed = []

    def OpenProcess(self, access, inherit, pid):
        self.opened.append((access, inherit, pid))
        return self.handle

    def QueryFullProcessImageNameW(self, handle, flags, buf, size_ref):
        if self.query_ok:
            buf.value = self.path
        return self.query_ok

    def GetProcessTimes(self, handle, created_ref, exited_ref, kern_ref, user_ref):
        if self.times_ok:
            created = ctypes.cast(created_ref, ctypes.POINTER(wintypes.FILETIME)).contents
            created.dwLowDateTime = self.ticks & 0xFFFFFFFF
            created.dwHighDateTime = self.ticks >> 32
        return self.times_ok

    def CloseHandle(self, handle):
        self.closed.append(handle)
        return True


def _windows(monkeypatch):
    monkeypatch.setattr(session_proc.os, "name", "nt")


# ---- chain ------------------------------------------------------------------


def test_chain_is_empty_off_windows_and_never_reads_the_process_table(monkeypatch):
    monkeypatch.setattr(session_proc.os, "name", "posix")

    def boom():
        raise AssertionError("the process table must not be read off Windows")
    monkeypatch.setattr(session_proc, "_snapshot", boom)
    assert session_proc.chain() == []


def test_chain_lists_ancestors_nearest_first(monkeypatch):
    _windows(monkeypatch)
    table = {100: (90, "child.exe"), 90: (80, "parent.exe"),
             80: (70, "grandparent.exe"), 70: (0, "system.exe")}
    details = {90: ("C:\\bin\\parent.exe", 100.0),
               80: ("C:\\bin\\grandparent.exe", 90.0),
               70: ("C:\\bin\\system.exe", 80.0)}
    called = []
    monkeypatch.setattr(session_proc, "_snapshot", lambda: table)

    def fake_details(pid):
        called.append(pid)
        return details[pid]
    monkeypatch.setattr(session_proc, "_details", fake_details)

    assert session_proc.chain(start_pid=100) == [
        {"pid": 90, "name": "parent.exe", "path": "C:\\bin\\parent.exe", "started": 100.0},
        {"pid": 80, "name": "grandparent.exe", "path": "C:\\bin\\grandparent.exe", "started": 90.0},
        {"pid": 70, "name": "system.exe", "path": "C:\\bin\\system.exe", "started": 80.0}]
    assert called == [90, 80, 70]


def test_chain_stops_at_max_depth_and_zero_depth_is_empty(monkeypatch):
    _windows(monkeypatch)
    table = {100: (90, "child.exe"), 90: (80, "parent.exe"), 80: (70, "grandparent.exe")}
    monkeypatch.setattr(session_proc, "_snapshot", lambda: table)
    monkeypatch.setattr(session_proc, "_details", lambda pid: ("", None))

    assert [row["pid"] for row in session_proc.chain(start_pid=100, max_depth=2)] == [90, 80]
    assert session_proc.chain(start_pid=100, max_depth=0) == []


def test_chain_empty_cases_are_empty(monkeypatch):
    _windows(monkeypatch)
    monkeypatch.setattr(session_proc, "_details", lambda pid: ("", None))
    monkeypatch.setattr(session_proc, "_snapshot", lambda: {})
    assert session_proc.chain(start_pid=100) == []

    monkeypatch.setattr(session_proc, "_snapshot", lambda: {100: (90, "child.exe")})
    assert session_proc.chain(start_pid=100) == []


def test_chain_breaks_a_parent_cycle(monkeypatch):
    _windows(monkeypatch)
    monkeypatch.setattr(session_proc, "_snapshot",
                        lambda: {1: (2, "one.exe"), 2: (1, "two.exe")})
    monkeypatch.setattr(session_proc, "_details", lambda pid: ("", None))

    assert [row["pid"] for row in session_proc.chain(start_pid=1)] == [2, 1]


def test_chain_returns_what_it_gathered_before_an_error(monkeypatch):
    _windows(monkeypatch)
    table = {100: (90, "child.exe"), 90: (80, "parent.exe"), 80: (70, "grandparent.exe")}
    monkeypatch.setattr(session_proc, "_snapshot", lambda: table)

    def flaky_details(pid):
        if pid == 80:
            raise OSError("the handle layer failed")
        return "", None
    monkeypatch.setattr(session_proc, "_details", flaky_details)

    assert [row["pid"] for row in session_proc.chain(start_pid=100)] == [90]


# ---- _snapshot ----------------------------------------------------------------


def test_snapshot_reads_every_process_row_and_closes_the_handle(monkeypatch):
    k32 = SnapshotK32(rows=[(10, 4, "child.exe"), (4, 0, "parent.exe")])
    monkeypatch.setattr(session_proc, "_kernel32", lambda: k32)

    assert session_proc._snapshot() == {10: (4, "child.exe"), 4: (0, "parent.exe")}
    assert k32.closed == [0x1234]


@pytest.mark.parametrize("bad_handle", [0, ctypes.c_void_p(-1).value])
def test_snapshot_failure_is_empty_and_has_no_handle_to_close(monkeypatch, bad_handle):
    k32 = SnapshotK32(rows=[(10, 4, "child.exe")], snapshot=bad_handle)
    monkeypatch.setattr(session_proc, "_kernel32", lambda: k32)

    assert session_proc._snapshot() == {}
    assert k32.closed == []


# ---- _details -----------------------------------------------------------------


def test_details_reads_the_image_path_and_converts_creation_time(monkeypatch):
    epoch_started = 1_700_000_000.0
    ticks = int((epoch_started + session_proc._EPOCH_DIFF_S) * 10_000_000)
    k32 = DetailsK32(ticks=ticks)
    monkeypatch.setattr(session_proc, "_kernel32", lambda: k32)

    path, started = session_proc._details(4242)
    assert path == "C:\\Windows\\explorer.exe"
    assert started == pytest.approx(epoch_started, abs=0.001)
    assert k32.opened == [(session_proc._QUERY_LIMITED, False, 4242)]
    assert k32.closed == [0x5678]


def test_details_open_failure_is_empty_and_closes_nothing(monkeypatch):
    k32 = DetailsK32(handle=0)
    monkeypatch.setattr(session_proc, "_kernel32", lambda: k32)

    assert session_proc._details(4242) == ("", None)
    assert k32.opened == [(session_proc._QUERY_LIMITED, False, 4242)]
    assert k32.closed == []


def test_details_query_failures_keep_the_other_detail(monkeypatch):
    ticks = int((1_700_000_000 + session_proc._EPOCH_DIFF_S) * 10_000_000)
    no_path = DetailsK32(query_ok=False, ticks=ticks)
    monkeypatch.setattr(session_proc, "_kernel32", lambda: no_path)
    path, started = session_proc._details(4242)
    assert path == "" and started == pytest.approx(1_700_000_000, abs=0.001)
    assert no_path.closed == [0x5678]

    no_times = DetailsK32(times_ok=False)
    monkeypatch.setattr(session_proc, "_kernel32", lambda: no_times)
    assert session_proc._details(4242) == ("C:\\Windows\\explorer.exe", None)
    assert no_times.closed == [0x5678]
