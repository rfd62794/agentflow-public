"""`uv sync` tolerant of a locked .venv exe (Overseer_Survives_Session_Death WP5).

A live `uv run` child - the hand-started `machine-sample --serve` shape this
directive retires, or any other - holds .venv shims/exes open on Windows, and
`uv sync` then fails part-way: on 2026-11-23 it left the tower-b venv half
uninstalled. A lock is transient, not a broken tree: wait a beat and retry a
small number of times instead of reporting a failure that resolves itself
seconds later. `update.uv_sync` delegates here; the port contract pins its
`uv_sync(repo)` signature, so the retry stays one call deep.
"""

from __future__ import annotations

import shutil
import subprocess
import time
from pathlib import Path

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

#: `uv sync` output markers meaning a file it must replace is held open -
#: Windows' os error 32/5 wordings plus the POSIX permission forms.
LOCK_MARKERS = ("used by another process", "access is denied", "os error 5",
                "permission denied", "being used by another",
                "the process cannot access the file")
LOCK_RETRIES = 3                    # attempts total when the exe is held open
LOCK_DELAY_S = 10


def run_once(repo: Path) -> tuple[int, str]:
    uv = shutil.which("uv")
    if uv is None:
        return -1, "uv not found on PATH"
    try:
        r = subprocess.run([uv, "sync"], cwd=repo, capture_output=True, text=True,
                           timeout=600, stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""
    return r.returncode, (r.stdout + r.stderr).strip()


def sync(repo: Path, *, run=None, sleep=None) -> tuple[int, str]:
    """`uv sync` with the locked-exe retry. Any non-lock failure returns
    immediately; `run`/`sleep` are the test seams."""
    run = run or run_once
    sleep = sleep or time.sleep
    code, out = run(repo)
    attempts = 1
    while (code != 0 and attempts < LOCK_RETRIES
           and any(marker in out.lower() for marker in LOCK_MARKERS)):
        sleep(LOCK_DELAY_S)
        code, out = run(repo)
        attempts += 1
    return code, out
