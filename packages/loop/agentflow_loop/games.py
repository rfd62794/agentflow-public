"""Is a game running? Three probes behind seams, each one fail-soft.

`game_active` answers (detected, reason) for the liveness hysteresis that enters
and leaves the `gaming` power mode. The probes run cheapest/most decisive first:

  foreground   SHQueryUserNotificationState: a fullscreen game reports
               QUNS_RUNNING_D3D_FULL_SCREEN (3) (QUNS_BUSY (2) is not a game: any fullscreen window sets it)
  process      a running process whose Name matches [power] game_processes, or
               whose ExecutablePath sits under a [power] game_dirs entry that
               exists on disk - the doctor.running_python_processes CIM query
               without the python filter
  gpu          nvidia-smi's utilization.gpu over [power] game_gpu_pct, only when
               the binary is on PATH

Every OS call is a seam and every seam failure is "not detected" for that
probe - matching resources.py's posture: an unreadable probe never raises and
never counts as a game. Off Windows each probe's own guard falls through to
"no signal" without a platform branch of its own.
"""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import subprocess
import time
from ctypes import wintypes
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import device_power

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

DEFAULT_GAME_DIRS = ("C:/Program Files (x86)/Steam/steamapps/common",
                     "C:/Program Files/Epic Games")
_QUNS_DETECTED = (3,)                   # QUNS_RUNNING_D3D_FULL_SCREEN only: QUNS_BUSY (2) fires for any
                                        # fullscreen window (a maximised terminal, a presentation) - a false
                                        # "game" on 2026-09-25 23:40 that throttled the laptop all night


def _notification_state() -> int | None:
    """SHQueryUserNotificationState's QUNS value, or None when the probe cannot
    answer (non-Windows, a failed call, a non-zero HRESULT)."""
    if os.name != "nt":
        return None
    try:
        state = wintypes.DWORD()
        hr = ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(state))
    except Exception:
        return None
    return int(state.value) if hr == 0 else None


def _processes() -> list[tuple[str, str]]:
    """(Name, ExecutablePath) per running process, via the same
    Get-CimInstance Win32_Process one-liner doctor.running_python_processes uses
    - minus its Name filter. A non-zero exit, empty stdout, bad JSON or a
    timeout is an empty list, never an error."""
    cmd = ("Get-CimInstance Win32_Process "
           "| Select-Object Name,ExecutablePath | ConvertTo-Json")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command", cmd],
                           capture_output=True, text=True, timeout=30,
                           stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return []
    if r.returncode != 0 or not r.stdout.strip():
        return []
    try:
        data = json.loads(r.stdout)
    except ValueError:
        return []
    rows = data if isinstance(data, list) else [data]
    return [(str(row.get("Name") or ""), str(row.get("ExecutablePath") or ""))
            for row in rows if isinstance(row, dict)]


#: The CIM query behind _processes shells out to a real PowerShell process and
#: the liveness tick asks far more often than a game's running state changes -
#: a scan this fresh is reused instead of re-shelling out every tick (the
#: quality.py cache's age-check shape, kept in memory).
PROCESS_SCAN_CACHE_S = 30.0
_proc_cache = SimpleNamespace(at=None, rows=[])


def _processes_cached(clock=time.monotonic) -> list[tuple[str, str]]:
    """_processes()'s result, held for PROCESS_SCAN_CACHE_S seconds. `clock` is
    the usual injectable seam so a test can fake the window."""
    now = clock()
    if _proc_cache.at is not None and now - _proc_cache.at < PROCESS_SCAN_CACHE_S:
        return _proc_cache.rows
    rows = _processes()
    _proc_cache.at, _proc_cache.rows = now, rows
    return rows


def _gpu_pct() -> float | None:
    """nvidia-smi's utilization.gpu reading; None (never 0) when the binary is
    absent, the call fails, or the output does not parse."""
    if not device_power.gpu_probe_allowed():
        return None
    if shutil.which("nvidia-smi") is None:
        return None
    try:
        r = subprocess.run(["nvidia-smi", "--query-gpu=utilization.gpu",
                            "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=3,
                           stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    try:
        return float(r.stdout.splitlines()[0].strip())
    except (IndexError, ValueError):
        return None


def default_seams() -> SimpleNamespace:
    return SimpleNamespace(notification_state=_notification_state,
                           processes=_processes_cached, gpu_pct=_gpu_pct,
                           gpu_probe_allowed=device_power.gpu_probe_allowed)


def _norm(path) -> str:
    return os.path.normcase(os.path.normpath(str(path)))


def _under_live_dir(exe: str, live_dir: str) -> bool:
    """True when exe's normalised path sits at or under live_dir - a real
    path-component containment check, not a bare string prefix, so a
    game_dir of ".../steamapps/common" does not also match an exe under the
    sibling ".../steamapps/commonBackup". Never raises; an unparsable path
    is "not under"."""
    try:
        return Path(_norm(exe)).is_relative_to(Path(live_dir))
    except (OSError, ValueError):
        return False


def game_active(settings, seams=None) -> tuple[bool, str]:
    """True + a reason when a game looks to be running. Every probe fails soft:
    an OS call that errors, times out, or is unavailable on this platform
    counts as "no" for that probe, never raises, and the checked-in reason
    says which probe fired (or that none did)."""
    seams = seams or default_seams()
    cfg = getattr(settings, "power", None) or {}

    try:
        quns = seams.notification_state()
    except Exception:
        quns = None
    if quns in _QUNS_DETECTED:
        return True, f"fullscreen (QUNS={quns})"

    try:
        procs = seams.processes()
    except Exception:
        procs = []
    names = {str(p).lower() for p in (cfg.get("game_processes") or [])}
    dirs = cfg.get("game_dirs")
    dirs = list(DEFAULT_GAME_DIRS) if dirs is None else list(dirs)
    live_dirs = [_norm(d) for d in dirs if Path(d).is_dir()]
    for name, exe in procs or []:
        if str(name).lower() in names:
            return True, f"process {name} matches game_processes"
        if exe and any(_under_live_dir(exe, d) for d in live_dirs):
            return True, f"process {name} under configured game_dirs"

    try:
        gpu = seams.gpu_pct()
        gpu = None if gpu is None else float(gpu)
    except Exception:
        gpu = None
    if gpu is not None:
        try:
            threshold = float(cfg.get("game_gpu_pct", 70))
        except (TypeError, ValueError):
            threshold = 70.0
        if gpu >= threshold:
            return True, f"gpu {gpu:g}% >= {threshold:g}%"

    return False, "no signal"
