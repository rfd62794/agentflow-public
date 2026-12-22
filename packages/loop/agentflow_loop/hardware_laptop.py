"""The laptop-side slice of the hardware-health sample (Hardware_Device_Profiles).

Split out of hardware_health.py to keep that file under the size limit: the
phase-2 seam readers' row normalisers, the profile-to-threshold mapping and the
battery_health / ac_power / gpu_thermal findings. hardware_health calls in and
re-exports `_probes_from_row`; nothing here imports hardware_health.
"""
from __future__ import annotations

from types import SimpleNamespace

from agentflow_loop import hardware_profile


def _float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _finding(fid, severity, message) -> dict:
    return {"id": fid, "severity": severity, "message": message}


def _truth(value) -> bool:
    """A threshold flag: bools and counts pass through, strings read the usual
    on-words (anything else, including "false", is off)."""
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on", "enabled",
                                         "auto")
    return bool(value)


def _norm_battery(raw) -> dict | None:
    """read_battery()'s dict: each field fail-soft, the cycle count defaults
    to "unknown" when the seam leaves it out (it is never 0)."""
    if not isinstance(raw, dict):
        return None
    status = _float(raw.get("status"))
    return {"charge_pct": _float(raw.get("charge_pct")),
            "status": int(status) if status is not None else None,
            "design_mwh": _float(raw.get("design_mwh")),
            "full_charge_mwh": _float(raw.get("full_charge_mwh")),
            "battery_health_pct": _float(raw.get("battery_health_pct")),
            "cycle_count": str(raw.get("cycle_count") or "unknown")}


def _norm_power_line(raw):
    """read_power_line()'s answer: "ac" or "battery"; anything else is unknown."""
    value = str(raw or "").strip().lower()
    return value if value in ("ac", "battery") else None


def _norm_gpu(raw) -> dict | None:
    """read_nvidia()'s dict: numbers fail-soft, throttle reasons kept as text."""
    if not isinstance(raw, dict):
        return None
    return {"temperature_c": _float(raw.get("temperature_c")),
            "power_w": _float(raw.get("power_w")),
            "clocks_mhz": _float(raw.get("clocks_mhz")),
            "util_pct": _float(raw.get("util_pct")),
            "memory_used_mib": _float(raw.get("memory_used_mib")),
            "throttle_reasons": str(raw.get("throttle_reasons") or "") or None}


def _norm_chassis(raw) -> list | None:
    """read_chassis_types()'s list: ints only; empty or garbage is None."""
    if not isinstance(raw, (list, tuple)):
        return None
    out = [int(v) for v in raw
           if isinstance(v, (int, float)) and not isinstance(v, bool)]
    return out or None


def _power_mode(settings):
    """power.current() fail-soft - the ac_power finding's "is the install in a
    full-power mode" input; None when the mode store cannot be read."""
    try:
        from agentflow_loop import power
        return power.current(settings)
    except Exception:                                                    # noqa: BLE001
        return None


def _probes_from_row(row) -> SimpleNamespace:
    """detect_class's probe evidence taken from a sample row: a battery that
    answered, an nvidia-smi that answered, and the enclosure chassis types.
    All absent on a row that never saw them - the honest desktop default."""
    row = row if isinstance(row, dict) else {}
    return SimpleNamespace(has_battery=row.get("battery") is not None,
                           has_nvidia=row.get("gpu") is not None,
                           chassis_types=row.get("chassis_types"))


def sample_laptop(row: dict, settings, probe) -> None:
    """Fill the phase-2 laptop fields of `row` in place from the seam `probe`."""
    # The phase-2 laptop seams (Hardware_Device_Profiles): the detection
    # evidence and the readings the new findings assess. read_battery wants
    # state_dir for the powercfg report's xml file.
    row["battery"] = _norm_battery(
        probe("read_battery", getattr(settings, "state_dir", None)))
    row["power_line"] = _norm_power_line(probe("read_power_line"))
    row["gpu"] = _norm_gpu(probe("read_nvidia"))
    row["chassis_types"] = _norm_chassis(probe("read_chassis_types"))
    limit = probe("read_charge_limit")
    row["charge_limit"] = str(limit) if limit else "unknown"
    row["power_mode"] = _power_mode(settings)
    row["device_class"] = hardware_profile.detect_class(_probes_from_row(row))


def profile_thresholds(prof, raw, defaults) -> dict:
    """The resolved profile mapped onto the threshold keys the findings read,
    with every explicit [hardware] key (`raw`) applied last."""
    t = dict(defaults)
    t["zone_temp_warn_c"] = prof.thermal_warn_c
    t["zone_temp_fail_c"] = prof.thermal_hot_c
    t["free_gb_warn"] = prof.disk_free_warn_gb
    t["free_gb_fail"] = prof.disk_free_crit_gb
    t["thermal_hot_sustain_minutes"] = prof.thermal_hot_sustain_minutes
    t["battery_health_warn_pct"] = prof.battery_health_warn_pct
    t["require_ac_for_full"] = prof.require_ac_for_full
    t["gpu_checks"] = prof.gpu_checks
    t.update(raw if isinstance(raw, dict) else {})   # explicit keys only -
    return t                                        # DEFAULTS would bury the profile


def laptop_findings(row: dict, t: dict, warn_c: float, fail_c: float) -> list:
    """battery_health, ac_power and (profile-gated) gpu_thermal findings."""
    out: list[dict] = []
    batt = row.get("battery")
    health = _float(batt.get("battery_health_pct")) \
        if isinstance(batt, dict) else None
    warn_pct = _float(t.get("battery_health_warn_pct"))
    if health is None:
        out.append(_finding("battery_health", "ok",
                            "battery health: unknown"))
    elif warn_pct is not None and health < warn_pct:
        out.append(_finding(
            "battery_health", "warn",
            f"battery health {health:g}% is under the {warn_pct:g}% line - "
            "the pack is wearing (full-charge vs design capacity)"))
    else:
        out.append(_finding(
            "battery_health", "ok",
            f"battery health: {health:g}% (full-charge vs design capacity)"))

    line = row.get("power_line")
    mode = str(row.get("power_mode") or "normal")
    if (_truth(t.get("require_ac_for_full")) and mode in ("full", "max")
            and line == "battery"):
        out.append(_finding(
            "ac_power", "warn",
            f"power mode is {mode!r} but the host is on battery - plug in or "
            "drop the mode (the profile requires AC for full power)"))
    else:
        out.append(_finding(
            "ac_power", "ok",
            f"power: {line or 'unknown'} (mode {mode})"))

    if _truth(t.get("gpu_checks")):
        gpu = row.get("gpu")
        temp = _float(gpu.get("temperature_c")) \
            if isinstance(gpu, dict) else None
        if temp is None:
            out.append(_finding("gpu_thermal", "ok",
                                "gpu temperature: unknown"))
        elif temp >= fail_c:
            out.append(_finding(
                "gpu_thermal", "fail",
                f"gpu temperature {temp:g}C - over the {fail_c:g}C fail line"))
        elif temp >= warn_c:
            out.append(_finding(
                "gpu_thermal", "warn",
                f"gpu temperature {temp:g}C - over the {warn_c:g}C warn line"))
        else:
            out.append(_finding("gpu_thermal", "ok",
                                f"gpu temperature: {temp:g}C"))
    return out
