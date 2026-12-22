"""hardware_profile: which of the three device classes this host is, and the
threshold bundle that comes with it (Hardware_Device_Profiles_Directive).

One flat set of [hardware] numbers cannot fit a desktop and a gaming laptop:
on the test laptop a sustained 92 C board zone under agent load is normal
gaming-class behaviour, while the Sensors defaults fail it at 90 - and a
desktop gets battery rows it cannot have. PROFILES carries one bundle per
class; `resolve(settings, probes)` picks the class (a valid
`[hardware] device_class` override wins, else `detect_class` over the
injected probe evidence) and merges PROFILES[class] under any explicit
[hardware] keys, which always win.

The class rule: a chassis type in LAPTOP_CHASSIS or a battery means
laptop-family; laptop-family plus an answering nvidia-smi is
`gaming_laptop`; laptop-family without it is `laptop`; everything else -
including every probe being None or garbage - is `desktop`.

This module only resolves and exposes the values. The sustained-hot rest,
quiet-hours and max_concurrent_agents enforcement are Alerts_And_Rest scope;
nothing here writes power state or touches the charge limit (vendor UI only).

Pure: no I/O at import time - the probes arrive already read.
"""

from __future__ import annotations

from dataclasses import dataclass

#: Win32_SystemEnclosure ChassisTypes values that mean a portable enclosure:
#: 8 Portable, 9 Laptop, 10 Notebook, 14 Sub-Notebook, 31 Convertible,
#: 32 Detachable.
LAPTOP_CHASSIS = frozenset({8, 9, 10, 14, 31, 32})

#: The three legal [hardware] device_class values (and detect_class's range).
DEVICE_CLASSES = ("desktop", "laptop", "gaming_laptop")

#: The classes that carry a battery: the doctor `hardware.battery` row exists
#: only for these.
LAPTOP_FAMILY = frozenset({"laptop", "gaming_laptop"})

#: The per-class defaults - the directive's Section 2 table. `none` cells are
#: None here (a desktop has no battery-health line and no profile agent cap),
#: and auto_rest ships off in every class: the opt-in rest policy itself is
#: Alerts_And_Rest scope, this table only exposes its inputs.
PROFILES: dict[str, dict] = {
    "desktop": {
        "thermal_warn_c": 80, "thermal_hot_c": 90,
        "thermal_hot_sustain_minutes": 5,
        "auto_rest": False, "rest_power_mode": "low",
        "rest_cooldown_minutes": 20,
        "battery_health_warn_pct": None, "require_ac_for_full": False,
        "quiet_hours": "", "max_concurrent_agents": None,
        "route_heavy_verify_to_desktops": False,
        "disk_free_warn_gb": 50, "disk_free_crit_gb": 20,
        "gpu_checks": False, "long_runs_allowed": True,
    },
    "laptop": {
        "thermal_warn_c": 85, "thermal_hot_c": 90,
        "thermal_hot_sustain_minutes": 5,
        "auto_rest": False, "rest_power_mode": "low",
        "rest_cooldown_minutes": 20,
        "battery_health_warn_pct": 80, "require_ac_for_full": True,
        "quiet_hours": "22:00-07:00", "max_concurrent_agents": 2,
        "route_heavy_verify_to_desktops": True,
        "disk_free_warn_gb": 20, "disk_free_crit_gb": 10,
        "gpu_checks": False, "long_runs_allowed": False,
    },
    "gaming_laptop": {
        "thermal_warn_c": 85, "thermal_hot_c": 90,
        "thermal_hot_sustain_minutes": 5,
        "auto_rest": False, "rest_power_mode": "low",
        "rest_cooldown_minutes": 20,
        "battery_health_warn_pct": 80, "require_ac_for_full": True,
        "quiet_hours": "22:00-07:00", "max_concurrent_agents": 2,
        "route_heavy_verify_to_desktops": True,
        "disk_free_warn_gb": 20, "disk_free_crit_gb": 10,
        "gpu_checks": True, "long_runs_allowed": False,
    },
}

_BOOL_KEYS = frozenset({"auto_rest", "require_ac_for_full",
                        "route_heavy_verify_to_desktops", "gpu_checks",
                        "long_runs_allowed"})
_STR_KEYS = frozenset({"rest_power_mode", "quiet_hours"})
_OPT_INT_KEYS = frozenset({"max_concurrent_agents"})
_OPT_NUM_KEYS = frozenset({"battery_health_warn_pct"})

_ON = frozenset({"1", "true", "yes", "on", "enabled", "auto"})
_OFF = frozenset({"0", "false", "no", "off", "disabled", ""})
_NONE_WORDS = frozenset({"none", "null", "unset"})


@dataclass(frozen=True)
class Profile:
    """One resolved device profile: the class, where it came from ("config"
    override or "detected"), every threshold the rest of the install reads,
    and the notes resolution left (an invalid override, a coerced-away key)."""
    device_class: str
    source: str
    thermal_warn_c: float
    thermal_hot_c: float
    thermal_hot_sustain_minutes: float
    auto_rest: bool
    rest_power_mode: str
    rest_cooldown_minutes: float
    battery_health_warn_pct: float | None
    require_ac_for_full: bool
    quiet_hours: str
    max_concurrent_agents: int | None
    route_heavy_verify_to_desktops: bool
    disk_free_warn_gb: float
    disk_free_crit_gb: float
    gpu_checks: bool
    long_runs_allowed: bool
    notes: tuple = ()


def _present(value) -> bool:
    """A probe reading counts as present: True, or a nonzero number (a count
    of batteries answers too). None, strings and other garbage count as
    absent - never a raise, never a different class on a hostile probe."""
    if value is True:
        return True
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value != 0
    return False


def _laptop_chassis(raw) -> bool:
    """Any int chassis type in LAPTOP_CHASSIS. Non-list input or non-int
    entries are garbage and count as absent."""
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return False
    return any(isinstance(v, int) and not isinstance(v, bool)
               and v in LAPTOP_CHASSIS for v in raw)


def detect_class(probes=None) -> str:
    """desktop | laptop | gaming_laptop from the injected probes' three
    fail-soft fields: has_battery (Win32_Battery present), has_nvidia
    (nvidia-smi answered), chassis_types (Win32_SystemEnclosure ints)."""
    laptop = _present(getattr(probes, "has_battery", None)) \
        or _laptop_chassis(getattr(probes, "chassis_types", None))
    if not laptop:
        return "desktop"
    return "gaming_laptop" if _present(getattr(probes, "has_nvidia", None)) \
        else "laptop"


def _bool(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        text = value.strip().lower()
        if text in _ON:
            return True
        if text in _OFF:
            return False
    raise ValueError(f"not a bool: {value!r}")


def _num(value) -> float:
    if isinstance(value, bool):
        raise ValueError(f"not a number: {value!r}")
    return float(value)


def _opt_num(value):
    if value is None or (isinstance(value, str)
                         and value.strip().lower() in _NONE_WORDS | {""}):
        return None
    return _num(value)


def _opt_int(value):
    if value is None or (isinstance(value, str)
                         and value.strip().lower() in _NONE_WORDS | {""}):
        return None
    if isinstance(value, bool):
        raise ValueError(f"not a count: {value!r}")
    n = int(value)                                   # raises on garbage
    if isinstance(value, float) and value != n:
        raise ValueError(f"not a whole number: {value!r}")
    return n


def _coerce(key, value):
    """One explicit [hardware] key into the field's type; a value the key's
    type cannot hold raises (resolve catches and keeps the profile value)."""
    if key in _BOOL_KEYS:
        return _bool(value)
    if key in _STR_KEYS:
        return str(value)
    if key in _OPT_INT_KEYS:
        return _opt_int(value)
    if key in _OPT_NUM_KEYS:
        return _opt_num(value)
    return _num(value)


def resolve(settings, probes=None) -> Profile:
    """The Profile for this install: `[hardware] device_class` when it names
    one of DEVICE_CLASSES (source "config"), else detect_class(probes)
    (source "detected"; an invalid override falls back with a note, never a
    raise). Threshold merge order: PROFILES[class], then every explicit
    [hardware] key - explicit config always beats the profile."""
    cfg = getattr(settings, "hardware", None)
    cfg = cfg if isinstance(cfg, dict) else {}
    notes: list[str] = []
    device_class = source = None
    if cfg.get("device_class") is not None:
        wanted = str(cfg["device_class"]).strip().lower()
        if wanted in PROFILES:
            device_class, source = wanted, "config"
        else:
            notes.append(f"invalid [hardware] device_class "
                         f"{cfg['device_class']!r} - detected instead")
    if device_class is None:
        device_class, source = detect_class(probes), "detected"
    values = dict(PROFILES[device_class])
    for key in values:
        if key not in cfg:
            continue
        try:
            values[key] = _coerce(key, cfg[key])
        except (TypeError, ValueError):
            notes.append(f"invalid [hardware] {key} {cfg[key]!r} - kept the "
                         f"{device_class} profile value")
    return Profile(device_class=device_class, source=source,
                   notes=tuple(notes), **values)
