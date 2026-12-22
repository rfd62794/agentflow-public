"""disk_pressure: the pure half of the disk-pressure janitor kind
(Disk_Pressure_Tiers_Janitor_Directive, first of the disk janitor set).

`config(settings)` resolves the [janitor.disk] bounds over the device
profile's disk_free_warn_gb/disk_free_crit_gb (explicit keys always win);
`free_gb` reads free space through the injected reader only; `tier` maps a
reading onto "ok" | "housekeeping" | "aggressive" | "critical". No I/O of its
own - the profile read goes through hardware_health.thresholds, which is
itself fail-soft, and every other input arrives as an argument.
"""

from __future__ import annotations

from pathlib import Path

KIND = "disk_pressure"

TIERS = ("ok", "housekeeping", "aggressive", "critical")

#: The absolute free-space floors the dispatch guards use
#: (AgentFlow_Devin_Store_Janitor_Directive item 4) - deliberately NOT the
#: profile-relative tier bounds: a dispatch is refused under DISPATCH_MIN and
#: a headless run never starts under HEADLESS_MIN, whatever the profile says.
DISPATCH_MIN_FREE_GB = 60.0
HEADLESS_MIN_FREE_GB = 30.0

#: [janitor.disk] defaults when no profile can answer - the laptop-class
#: bounds, so a profile read failure degrades to the tighter rule, never to
#: no rule at all.
DEFAULT_VOLUME = "C:"
FALLBACK_OK_GB = 20.0
FALLBACK_CRITICAL_GB = 10.0
DEFAULT_TEMP_OUTPUT_HOURS = 24.0


def _num(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _profile_bounds(settings) -> tuple[float, float]:
    """(ok_gb, critical_gb) from the resolved device profile - its
    disk_free_warn_gb/disk_free_crit_gb under the names
    hardware_health.thresholds() exposes (free_gb_warn / free_gb_fail). A
    raise, or a non-numeric bound, degrades to the laptop-class 20/10."""
    try:
        from agentflow_loop import hardware_health
        t = hardware_health.thresholds(settings)
        ok, crit = _num(t.get("free_gb_warn")), _num(t.get("free_gb_fail"))
        if ok is None or crit is None:
            raise ValueError("profile disk bounds unreadable")
        return ok, crit
    except Exception:                                                    # noqa: BLE001
        return FALLBACK_OK_GB, FALLBACK_CRITICAL_GB


def config(settings) -> dict:
    """[janitor.disk] over the profile bounds: `ok_gb` defaults to the
    profile's warn line, `critical_gb` to its crit line, `aggressive_gb` to
    their rounded midpoint, `volume` to C: and `temp_output_hours` to 24.
    Every explicit key wins over the profile."""
    raw = getattr(settings, "janitor", None) or {}
    get = raw.get if isinstance(raw, dict) else (lambda k, d=None: getattr(raw, k, d))
    disk = get("disk", {})
    disk = disk if isinstance(disk, dict) else {}
    prof_ok, prof_crit = _profile_bounds(settings)
    ok = _num(disk.get("ok_gb"))
    crit = _num(disk.get("critical_gb"))
    aggressive = _num(disk.get("aggressive_gb"))
    if ok is None:
        ok = prof_ok
    if crit is None:
        crit = prof_crit
    if aggressive is None:
        aggressive = float(round((ok + crit) / 2))
    hours = _num(disk.get("temp_output_hours"))
    return {"volume": str(disk.get("volume") or DEFAULT_VOLUME),
            "ok_gb": ok, "aggressive_gb": aggressive, "critical_gb": crit,
            "temp_output_hours": hours if hours is not None and hours > 0
            else DEFAULT_TEMP_OUTPUT_HOURS}


def free_gb(volume, free_reader):
    """Free GB on `volume`, or None when the reader cannot answer. The reader
    may return a number for the volume or a volumes table in
    hardware_health_io.read_volumes()'s shape ({"drive","free_gb"} rows) -
    both are accepted, so a test injects `lambda v: 9.9` while the real seam
    hands over the WMI table for the tier to mine."""
    try:
        raw = free_reader(volume)
    except Exception:                                                    # noqa: BLE001
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    if isinstance(raw, (list, tuple)):
        wanted = str(volume).rstrip(":/\\").upper()
        for row in raw:
            if not isinstance(row, dict):
                continue
            drive = str(row.get("drive") or "").rstrip(":/\\").upper()
            if drive == wanted:
                return _num(row.get("free_gb"))
    return None


def tier(free, cfg: dict) -> str:
    """The pressure tier for `free` GB under cfg's bounds:
    free >= ok_gb is "ok"; aggressive_gb <= free < ok_gb is "housekeeping";
    critical_gb <= free < aggressive_gb is "aggressive"; free < critical_gb
    is "critical". An unreadable reading is "ok" - never a guess; the caller
    adds the one `errors` line."""
    n = _num(free)
    if n is None or n >= cfg["ok_gb"]:
        return "ok"
    if n >= cfg["aggressive_gb"]:
        return "housekeeping"
    if n >= cfg["critical_gb"]:
        return "aggressive"
    return "critical"


def volume_for(path) -> str:
    """The drive `path` lives on, in read_volumes()'s "C:" spelling; "" when
    the path carries no drive (POSIX, or an unreadable value) so the caller
    falls back to cfg["volume"]."""
    try:
        return str(Path(path).drive).rstrip(":/\\")
    except (TypeError, ValueError):
        return ""


def state_free_gb(settings, free_reader=None) -> float | None:
    """Free GB on the drive settings.state_dir sits on (the "state drive" the
    dispatch guard measures), through this module's own free_gb. The reader
    defaults to hardware_health_io.read_volumes - the same table the janitor
    seam serves. None when anything cannot answer; callers fail open."""
    if free_reader is None:
        from agentflow_loop import hardware_health_io
        free_reader = hardware_health_io.read_volumes
    volume = volume_for(getattr(settings, "state_dir", "") or "") \
        or config(settings)["volume"]
    return free_gb(volume, free_reader)


def dispatch_floor_gb(settings) -> float:
    """The free-GB floor for a NEW dispatch: `[janitor.disk] dispatch_min_free_gb`
    over DISPATCH_MIN_FREE_GB (60). 0 turns the floor off. Only a real TOML
    number counts: a missing, quoted (string), boolean, negative, NaN or
    infinite value is the default and never an error - a config typo must not
    silently remove a safety floor. HEADLESS_MIN_FREE_GB is deliberately NOT
    configurable here."""
    try:
        raw = getattr(settings, "janitor", None) or {}
        get = raw.get if isinstance(raw, dict) else (lambda k, d=None: getattr(raw, k, d))
        disk = get("disk", {})
        value = disk.get("dispatch_min_free_gb") if isinstance(disk, dict) else None
        # Real numbers only: float() would accept "1_0", "4e1" and "1e400", so a quoted
        # typo could silently lower (or stall) the floor.
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return DISPATCH_MIN_FREE_GB
        n = float(value)
        if n != n or n in (float("inf"), float("-inf")) or n < 0:
            return DISPATCH_MIN_FREE_GB
        return n
    except Exception:                                                    # noqa: BLE001
        return DISPATCH_MIN_FREE_GB


def floor_hold(free, floor_gb: float, what: str) -> str | None:
    """The refusal reason when `free` GB is under `floor_gb`, else None. An
    unreadable reading (None) never holds - the same fail-open posture tier()
    takes toward an unmeasurable volume."""
    n = _num(free)
    if n is None or n >= floor_gb:
        return None
    return (f"{what}: {n:.1f} GB free on the state drive "
            f"< {float(floor_gb):g} GB floor")
