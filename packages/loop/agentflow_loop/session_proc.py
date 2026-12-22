"""Best-effort process ancestry for session identification (Windows only).

`chain()` lists this process's ancestors, nearest first, as dicts
`{pid, name, path, started}` (`started` is epoch seconds or None). It exists so a
mail sender with NO Claude Code env vars - Claude Desktop calling the mail CLI or
MCP, a Devin shell, a bare task - can still be told apart by the image it runs
under. It only reads: OpenProcess(QUERY_LIMITED_INFORMATION), never a terminate or
signal call. Any failure, a non-Windows host, or a missing API returns what was
gathered so far (usually []): session_identity treats that as 'unknown-client'.
"""

from __future__ import annotations

import os

_QUERY_LIMITED = 0x1000
_SNAPSHOT_PROCESS = 0x2
_EPOCH_DIFF_S = 11644473600          # FILETIME (1601) -> unix epoch


def _kernel32():
    """kernel32 with explicit prototypes: 64-bit HANDLEs must not be truncated to int."""
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    ft = ctypes.POINTER(wintypes.FILETIME)
    k32.GetProcessTimes.argtypes = [wintypes.HANDLE, ft, ft, ft, ft]
    k32.GetProcessTimes.restype = wintypes.BOOL
    return k32


def _snapshot() -> dict[int, tuple[int, str]]:
    """{pid: (parent pid, exe file name)} for every process, via Toolhelp32."""
    import ctypes
    from ctypes import wintypes

    class ENTRY(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
                    ("szExeFile", ctypes.c_wchar * 260)]

    k32 = _kernel32()
    k32.Process32FirstW.argtypes = k32.Process32NextW.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(ENTRY)]
    k32.Process32FirstW.restype = k32.Process32NextW.restype = wintypes.BOOL
    snap = k32.CreateToolhelp32Snapshot(_SNAPSHOT_PROCESS, 0)
    out: dict[int, tuple[int, str]] = {}
    if not snap or snap == ctypes.c_void_p(-1).value:
        return out
    try:
        entry = ENTRY()
        entry.dwSize = ctypes.sizeof(ENTRY)
        ok = k32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            out[entry.th32ProcessID] = (entry.th32ParentProcessID, entry.szExeFile)
            ok = k32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        k32.CloseHandle(snap)
    return out


def _details(pid: int) -> tuple[str, float | None]:
    """(full image path, creation time as epoch seconds) for a pid; ("", None) when
    the process cannot be opened."""
    import ctypes
    from ctypes import wintypes
    k32 = _kernel32()
    handle = k32.OpenProcess(_QUERY_LIMITED, False, pid)
    if not handle:
        return "", None
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        path = buf.value if k32.QueryFullProcessImageNameW(
            handle, 0, buf, ctypes.byref(size)) else ""
        created, exited, kern, user = (wintypes.FILETIME() for _ in range(4))
        started = None
        if k32.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited),
                               ctypes.byref(kern), ctypes.byref(user)):
            ticks = (created.dwHighDateTime << 32) | created.dwLowDateTime
            started = ticks / 10_000_000 - _EPOCH_DIFF_S
        return path, started
    finally:
        k32.CloseHandle(handle)


def chain(start_pid: int | None = None, max_depth: int = 12) -> list[dict]:
    """Ancestors of `start_pid` (default: this process), nearest first. Never raises."""
    found: list[dict] = []
    try:
        if os.name != "nt":
            return found
        table = _snapshot()
        pid = start_pid if start_pid is not None else os.getpid()
        seen: set[int] = set()
        for _ in range(max_depth):
            parent = table.get(pid)
            if parent is None or pid in seen:
                break
            seen.add(pid)
            ppid = parent[0]
            if ppid not in table:
                break
            path, started = _details(ppid)
            found.append({"pid": ppid, "name": table[ppid][1], "path": path,
                          "started": started})
            pid = ppid
    except Exception:                                            # noqa: BLE001
        pass
    return found
