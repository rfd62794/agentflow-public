"""Which chrome.exe processes are automation, not a user's browser.

Headless / remote-debugging Chrome (Playwright, Chrome MCP, test runs) has no
visible window by design, so the watchdog must never read it as a zombie
session. A process is automation when its command line carries --headless or
--remote-debugging-*, or when any ancestor in the chrome tree does (renderer
and GPU children usually do not repeat the flag).
"""

from __future__ import annotations

import json
import os
import subprocess

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
_MARKERS = ("--headless", "--remote-debugging-")


def is_automation_cmdline(cmdline) -> bool:
    text = str(cmdline or "").lower()
    return any(m in text for m in _MARKERS)


def automation_pids(procs: dict) -> set[int]:
    """procs: {pid: (ppid, cmdline)} for chrome.exe. Returns every pid that is
    an automation root or descends from one."""
    roots = {p for p, (_pp, cmd) in procs.items() if is_automation_cmdline(cmd)}
    found = set(roots)
    for pid in procs:
        seen, cur = set(), pid
        while cur in procs and cur not in seen:
            if cur in roots:
                found.add(pid)
                break
            seen.add(cur)
            cur = procs[cur][0]
    return found


def read_chrome_procs() -> dict | None:
    """{pid: (ppid, cmdline)} for live chrome.exe via CIM; None when unreadable
    (unknown must never be treated as "not automation" by the caller)."""
    script = ("Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
              "Select-Object ProcessId,ParentProcessId,CommandLine | ConvertTo-Json -Compress")
    try:
        done = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                              capture_output=True, text=True, timeout=30,
                              stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
        if done.returncode != 0:
            return None
        data = json.loads(done.stdout) if done.stdout.strip() else []
        if isinstance(data, dict):
            data = [data]
        return {int(r["ProcessId"]): (int(r["ParentProcessId"]), r.get("CommandLine") or "")
                for r in data}
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return None


def default_automation_pids() -> set[int] | None:
    procs = read_chrome_procs()
    return None if procs is None else automation_pids(procs)
