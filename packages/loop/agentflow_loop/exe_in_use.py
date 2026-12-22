"""Is an executable open because it is simply running? Used by the core's venv check."""

import os

#: Prints the full path of every running process with this image name, one per line.
_PATHS_SCRIPT = ("Get-CimInstance Win32_Process | Where-Object { $_.Name -eq '%s' } "
                 "| ForEach-Object { $_.ExecutablePath }")
IN_USE = "in use by a running command"
NOT_LOCKED = "not locked"
LOCK_UNKNOWN = "lock state unknown"
_ERROR_MORE_DATA = 234
_SESSION_KEY_CHARS = 33            # CCH_RM_SESSION_KEY + the terminating NUL


def _same(a, b) -> bool:
    return os.path.normcase(os.path.realpath(str(a))) == os.path.normcase(os.path.realpath(str(b)))


def restart_manager_holders(path) -> list[int] | None:
    """PIDs holding `path` open, enumerated through the Windows Restart Manager.

    This is the installer API behind Explorer's "file in use" dialog: it reads
    the object-manager state and never opens the file itself, so probing a
    running agentflow.exe cannot perturb or falsely lock it. None means the
    probe itself failed; an empty list means no holder (and always the answer
    off Windows, where a running executable is replaceable).
    """
    if os.name != "nt":
        return []
    try:
        import ctypes
        from ctypes import wintypes

        class FILETIME(ctypes.Structure):
            _fields_ = [("dwLowDateTime", wintypes.DWORD),
                        ("dwHighDateTime", wintypes.DWORD)]

        class RM_UNIQUE_PROCESS(ctypes.Structure):
            _fields_ = [("dwProcessId", wintypes.DWORD),
                        ("ProcessStartTime", FILETIME)]

        class RM_PROCESS_INFO(ctypes.Structure):
            _fields_ = [("Process", RM_UNIQUE_PROCESS),
                        ("strAppName", wintypes.WCHAR * 256),
                        ("strServiceShortName", wintypes.WCHAR * 64),
                        ("ApplicationType", wintypes.DWORD),
                        ("AppStatus", wintypes.ULONG),
                        ("TSSessionId", wintypes.DWORD),
                        ("bRestartable", wintypes.BOOL)]

        api = ctypes.WinDLL("rstrtmgr", use_last_error=True)
        api.RmStartSession.argtypes = [ctypes.POINTER(wintypes.DWORD),
                                       wintypes.DWORD, wintypes.LPWSTR]
        api.RmRegisterResources.argtypes = [
            wintypes.DWORD, wintypes.UINT, ctypes.POINTER(wintypes.LPCWSTR),
            wintypes.UINT, ctypes.c_void_p, wintypes.UINT, ctypes.c_void_p]
        api.RmGetList.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.UINT),
                                  ctypes.POINTER(wintypes.UINT),
                                  ctypes.POINTER(RM_PROCESS_INFO),
                                  ctypes.POINTER(wintypes.DWORD)]
        api.RmEndSession.argtypes = [wintypes.DWORD]
        for fn in (api.RmStartSession, api.RmRegisterResources,
                   api.RmGetList, api.RmEndSession):
            fn.restype = wintypes.DWORD

        session = wintypes.DWORD()
        key = ctypes.create_unicode_buffer(_SESSION_KEY_CHARS)
        if api.RmStartSession(ctypes.byref(session), 0, key) != 0:
            return None
        try:
            files = (wintypes.LPCWSTR * 1)(str(path))
            if api.RmRegisterResources(session.value, 1, files, 0, None, 0, None) != 0:
                return None
            infos = None
            for _attempt in range(3):
                needed = wintypes.UINT(0)
                count = wintypes.UINT(len(infos) if infos is not None else 0)
                reasons = wintypes.DWORD(0)
                rc = api.RmGetList(session.value, ctypes.byref(needed),
                                   ctypes.byref(count), infos,
                                   ctypes.byref(reasons))
                if rc == 0:
                    if infos is None:
                        return []
                    return [infos[i].Process.dwProcessId for i in range(count.value)]
                if rc != _ERROR_MORE_DATA or not needed.value:
                    return None
                infos = (RM_PROCESS_INFO * needed.value)()
            return None
        finally:
            api.RmEndSession(session.value)
    except Exception:                                            # noqa: BLE001
        return None


def running_exe(exe, run) -> bool | None:
    """Is a process running from exactly this executable file? Any `agentflow` command
    (the check itself included) holds its own exe open, which is not the half-finished sync
    the lock probe looks for - but another checkout's agentflow.exe says nothing about this
    one, so the full path is compared, not the image name. None means the process listing
    itself failed. `run(argv) -> (exit code, output)` is the caller's subprocess seam."""
    if os.name != "nt":
        return False
    name = os.path.basename(str(exe))
    code, out = run(["powershell", "-NoProfile", "-NonInteractive", "-Command", _PATHS_SCRIPT % name])
    if code != 0:
        return None
    return any(_same(line.strip(), exe) for line in out.splitlines() if line.strip())


def lock_state(exe, run, exe_locked) -> str | None:
    """"not locked", "in use by a running command", "lock state unknown", or
    None when the exe is held by something that is not running it - the mid-sync shape."""
    locked = exe_locked(exe)
    if locked is None:
        return LOCK_UNKNOWN
    if not locked:
        return NOT_LOCKED
    running = running_exe(exe, run)
    if running is None:
        return LOCK_UNKNOWN
    return IN_USE if running else None
