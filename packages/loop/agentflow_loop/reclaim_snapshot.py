"""The process table behind `agentflow reclaim` - the only place processes are
listed for it. Win32_Process through PowerShell, JSON out, dependency-free: the
same read janitor._list_processes makes, plus WorkingSetSize for the MB column.
Windows-first like every other live-process read in this repo; anything
unreadable is an empty table so detection fails safe.
"""

from __future__ import annotations

import json
import os
import subprocess

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def snapshot() -> list[dict]:
    """One {"pid", "ppid", "name", "cmdline", "rss_mb", "created"} row per live
    process (created = epoch seconds, rss_mb = WorkingSetSize in MiB). cmdline
    is None when unreadable - a null/empty CommandLine is exactly how an
    elevated or another account's process shows up. [] off Windows or on any
    read failure."""
    if os.name != "nt":
        return []
    ps = ("Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,Name,"
          "CommandLine,WorkingSetSize,"
          "@{n='Created';e={[int]([DateTimeOffset]$_.CreationDate).ToUnixTimeSeconds()}}"
          " | ConvertTo-Json -Compress")
    try:
        p = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                           capture_output=True, text=True, timeout=60,
                           stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return []
    if p.returncode != 0 or not p.stdout.strip():
        return []
    try:
        rows = json.loads(p.stdout, strict=False)   # a command line can carry a raw control char
    except ValueError:
        return []
    if isinstance(rows, dict):                   # one row: ConvertTo-Json emits an object
        rows = [rows]
    out = []
    for row in rows if isinstance(rows, list) else []:
        try:
            cmdline = row.get("CommandLine")
            out.append({"pid": int(row["ProcessId"]),
                        "ppid": int(row.get("ParentProcessId") or 0),
                        "name": str(row.get("Name") or ""),
                        "cmdline": str(cmdline) if cmdline else None,
                        "rss_mb": float(row.get("WorkingSetSize") or 0) / 1048576,
                        "created": float(row.get("Created") or 0)})
        except (TypeError, ValueError, AttributeError):
            continue
    return out
