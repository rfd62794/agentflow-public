"""Run a command on WinSta0\\agentflow-dispatch - the whole subtree renders off-screen.

SetThreadDesktop moves THIS thread's desktop; CreateProcess then inherits it
for every descendant, so console children (git/uv/powershell) can never paint
a window. Usage: pythonw run-hidden.pyw <cmd> [args...] -> exit code.
"""

import ctypes
import ctypes.wintypes as wt
import subprocess
import sys

DESKTOP = "agentflow-dispatch"


def switch_to_hidden_desktop() -> bool:
    user32 = ctypes.windll.user32
    user32.CreateDesktopW.argtypes = [
        wt.LPCWSTR, wt.LPCWSTR, wt.LPVOID, wt.DWORD, wt.DWORD, wt.LPVOID]
    user32.CreateDesktopW.restype = wt.HANDLE
    user32.SetThreadDesktop.argtypes = [wt.HANDLE]
    user32.SetThreadDesktop.restype = wt.BOOL
    handle = user32.CreateDesktopW(DESKTOP, None, None, 0, 0x000F01FF, None)
    if not handle:
        return False
    return bool(user32.SetThreadDesktop(handle))


def main() -> int:
    if len(sys.argv) < 2:
        return 2
    desktop_ok = switch_to_hidden_desktop()
    # Console-subsystem children allocate a conhost window that renders on
    # the interactive desktop no matter which thread desktop we picked —
    # the popped, empty window is user-visible and its close kills the
    # whole tree. CREATE_NO_WINDOW stops the allocation outright; the
    # desktop switch still covers grandchildren that make real windows.
    flags = subprocess.CREATE_NO_WINDOW
    if not desktop_ok:
        flags |= subprocess.DETACHED_PROCESS
    proc = subprocess.Popen(sys.argv[1:], creationflags=flags)
    return proc.wait()


if __name__ == "__main__":
    raise SystemExit(main())
