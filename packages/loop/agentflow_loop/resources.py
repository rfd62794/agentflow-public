"""Skip a tick rather than starve the machine."""

from __future__ import annotations

import ctypes
import json
import os
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import power


class _MemoryStatus(ctypes.Structure):
    _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]


def free_ram_gb() -> float:
    if os.name == "nt":
        status = _MemoryStatus()
        status.dwLength = ctypes.sizeof(_MemoryStatus)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
        return status.ullAvailPhys / 1024**3
    return os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") / 1024**3


def enough_ram(settings, free=free_ram_gb) -> tuple[bool, str]:
    have, need = round(free(), 1), float(power.mode_limits(settings).min_free_ram_gb)
    if have < need:
        return False, f"only {have} GB free RAM (floor {need} GB); tick skipped"
    return True, ""


# --- the composite gate ----------------------------------------------------------
#
# resources_ok is the tick's go/no-go hardware check. Every probe and the persisted
# sample IO comes through `seams`, so tests never touch the real machine.


def _system_times() -> tuple[int, int]:
    """(idle, total) from GetSystemTimes. FILETIMEs are 8 bytes, so c_ulonglong slots in;
    the kernel counter already includes idle."""
    idle, kernel, user = ctypes.c_ulonglong(), ctypes.c_ulonglong(), ctypes.c_ulonglong()
    ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user))
    return idle.value, kernel.value + user.value


def cpu_load_pct(interval_s: float = 0.5) -> float:
    """One point-in-time CPU reading, 0-100. The gate turns single readings into a
    sustained check across calls; this is only the probe.

    Windows: the busy share of the GetSystemTimes counters over a short in-call sample.
    POSIX: the 1-minute load average per CPU - already a smoothed value, and allowed to
    read over 100 when runnable work is queued.
    """
    if os.name == "nt":
        idle1, total1 = _system_times()
        time.sleep(interval_s)
        idle2, total2 = _system_times()
        span = total2 - total1
        if span <= 0:
            return 0.0
        return min(100.0, max(0.0, 100.0 * (1.0 - (idle2 - idle1) / span)))
    return max(0.0, 100.0 * os.getloadavg()[0] / (os.cpu_count() or 1))


class _PowerStatus(ctypes.Structure):
    _fields_ = [("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte),
                ("BatteryLifePercent", ctypes.c_ubyte), ("SystemStatusFlag", ctypes.c_ubyte),
                ("BatteryLifeTime", ctypes.c_ulong), ("BatteryFullLifeTime", ctypes.c_ulong)]


def on_battery() -> bool:
    """Windows: GetSystemPowerStatus ACLineStatus == 0 means running on battery.

    POSIX installs are assumed desktops/servers on AC (a documented assumption, not a
    probe), and a status Windows cannot report (ACLineStatus 255 Unknown, or a failed
    call) fails open rather than stop the loop.
    """
    if sys.platform != "win32":
        return False
    status = _PowerStatus()
    if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status)):
        return False
    return status.ACLineStatus == 0


# The sustained-CPU window persists its last reading under state.json's "cpu" key
# ({"pct", "at", "over_since"}). state.State round-trips the same key, so the tick's
# own st.save calls preserve it between runs.
CPU_KEY = "cpu"


def _load_cpu(path: Path) -> dict:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    sample = raw.get(CPU_KEY)
    return dict(sample) if isinstance(sample, dict) else {}


def _save_cpu(path: Path, sample: dict) -> None:
    """Merge the sample under state.json's "cpu" key, leaving the tick's keys alone."""
    path = Path(path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raw = {}
    except (OSError, ValueError):
        raw = {}
    raw[CPU_KEY] = sample
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".cpu-", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(raw, handle, indent=1)
    os.replace(tmp, path)


def default_seams() -> SimpleNamespace:
    return SimpleNamespace(free_ram=free_ram_gb, cpu_pct=cpu_load_pct, on_battery=on_battery,
                           load_cpu=_load_cpu, save_cpu=_save_cpu)


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _parse(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def resources_ok(settings, now: datetime, seams=None) -> tuple[bool, str]:
    """(ok, reason) for the tick: free-RAM floor, then the battery rule, then the
    sustained-CPU ceiling. Unset limits keys reproduce the RAM-only check.

    Sustained, not instantaneous: each call records the reading under state.json's
    "cpu" key and trips only when consecutive calls stayed over the ceiling for the
    whole cpu_sample_seconds window. The window rides the tick's cadence instead of
    sleeping inside the check - a 60-second in-call measurement would stall every tick
    and still see just one interval - so one spike between samples never gates.
    """
    seams = seams or default_seams()
    ok, why = enough_ram(settings, free=seams.free_ram)
    if not ok:
        return ok, why
    limits = power.mode_limits(settings, now)
    if getattr(limits, "skip_on_battery", False) and seams.on_battery():
        return False, "on battery and limits.skip_on_battery is set; tick skipped"
    ceiling = float(getattr(limits, "max_cpu_pct", 0) or 0)
    if ceiling <= 0:
        return True, ""
    window = float(getattr(limits, "cpu_sample_seconds", 60) or 60)
    pct = round(float(seams.cpu_pct()), 1)
    try:
        sample = seams.load_cpu(settings.state_file)
    except OSError:
        sample = {}
    over_since = _parse(sample.get("over_since"))
    if pct <= ceiling:
        _save(settings, seams, {"pct": pct, "at": _iso(now)})
        return True, ""
    over_since = over_since or now
    _save(settings, seams, {"pct": pct, "at": _iso(now), "over_since": _iso(over_since)})
    if (now - over_since).total_seconds() >= window:
        return False, (f"sustained CPU {pct}% over the {ceiling:g}% ceiling for "
                       f"{window:g}s+ (over since {_iso(over_since)}); tick skipped")
    return True, ""


def _save(settings, seams, sample: dict) -> None:
    """A failed sample write must never stop the loop; the gate just stays instantaneous."""
    try:
        seams.save_cpu(settings.state_file, sample)
    except OSError:
        pass
