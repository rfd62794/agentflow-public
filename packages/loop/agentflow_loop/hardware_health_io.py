"""hardware_health's IO half - every Windows read the health sampler needs,
behind one `seams` namespace (Hardware_Health_Sensors_Directive, phase 1).

All built-ins, all unprivileged, all fail-soft (None on any error, never an
exception; the repo's standing no-third-party-sensor rule):

- read_thermal_zones():  [celsius, ...] - `\\Thermal Zone Information(*)\\Temperature`
                         (Kelvin, converted here), Get-Counter first and
                         typeperf as the fallback. Board zones, not the CPU
                         package - hardware_health labels them zone0..zoneN.
- read_cpu_performance(): {"performance_pct", "load_pct"} - `% Processor
                         Performance` (107 = turbo, under 100 = limited) and
                         `% Processor Time` (the load the throttle rule gates
                         on), one Get-Counter call.
- read_physical_disks(): [{"name","health","operational","media","size_gb"}]
                         from Get-PhysicalDisk. Health/Operational are enum
                         strings, never ids.
- read_volumes():        [{"drive","free_gb"}] for fixed drives
                         (Win32_LogicalDisk DriveType=3).
- read_event_counts(hours): {"<provider>/<id>": count} for the watched set
                         below - counts only, event message text is never
                         selected.
- read_uptime_and_last_boot(): {"last_boot", "uptime_h"} from
                         Win32_OperatingSystem.
- read_fan_count():      int from Win32_Fan (0 is a real answer - desktops
                         commonly expose no fan objects; None is "unknown").

The laptop seams (Hardware_Device_Profiles_Directive, phase 2):

- read_battery(state_dir): Win32_Battery charge percent and BatteryStatus plus
                         design/full-charge capacity (mWh) parsed from
                         `powercfg /batteryreport /xml` written under
                         state_dir; battery_health_pct is
                         round(full/design*100). The cycle count is NOT
                         reported - the field is the literal "unknown", not 0.
- read_power_line():     PowerLineStatus as "ac" or "battery"
                         (SystemInformation.PowerStatus).
- read_nvidia():         one nvidia-smi query: temperature, power, graphics
                         clock, utilisation, memory used, active throttle
                         reasons. The fan is not queried (N/A on laptops).
- read_chassis_types():  Win32_SystemEnclosure ChassisTypes as ints
                         (8/9/10/14/31/32 = portable enclosures).
- read_charge_limit():   always the string "unknown" - the limit lives in
                         vendor UI (FanControl and friends); the one honest
                         place that says so. No read, never a write.

Every PowerShell runs `-NoProfile -NonInteractive` under a hard _TIMEOUT_S
with CREATE_NO_WINDOW; off Windows each reader returns None without trying.
"""

from __future__ import annotations

import json
import os
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import device_power

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
_TIMEOUT_S = 20

#: The (provider, id) pairs read_event_counts counts over the trailing window -
#: from the directive's probe of the Tower A: Kernel-Power 41 and EventLog
#: 6008 are the unexpected/power-cut shutdowns, WHEA-Logger and the disk ids
#: are hardware error events, Kernel-Processor-Power 37/55 are firmware
#: throttle notices. None as id = every event from that provider.
EVENT_WATCH = (
    ("Microsoft-Windows-Kernel-Power", 41),
    ("EventLog", 6008),
    ("Microsoft-Windows-WHEA-Logger", None),
    ("disk", 7),
    ("disk", 11),
    ("disk", 51),
    ("disk", 55),
    ("disk", 129),
    ("disk", 153),
    ("Microsoft-Windows-Kernel-Processor-Power", 37),
    ("Microsoft-Windows-Kernel-Processor-Power", 55),
)


def _ps(script: str) -> str | None:
    """One PowerShell call -> stdout, or None on any failure (non-zero exit,
    empty output, timeout, no binary)."""
    if os.name != "nt":
        return None
    try:
        done = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, timeout=_TIMEOUT_S,
            stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except Exception:                                                    # noqa: BLE001
        return None
    if done.returncode != 0 or not done.stdout.strip():
        return None
    return done.stdout


def _ps_json(script: str):
    """_ps + json.loads; a single object becomes [object] so readers always see
    a list. None on any failure."""
    out = _ps(script)
    if out is None:
        return None
    try:
        data = json.loads(out)
    except ValueError:
        return None
    return data if isinstance(data, list) else [data]


def _numbers(text: str) -> list[float] | None:
    """typeperf's last CSV line -> its float columns (the timestamp is column
    0 and dropped). None when nothing parses."""
    try:
        lines = [ln for ln in str(text).splitlines() if ln.startswith('"')]
        if not lines:
            return None
        fields = [f.strip().strip('"') for f in lines[-1].split('","')]
        return [float(f) for f in fields[1:] if f]
    except (IndexError, ValueError):
        return None


def _typeperf(counter: str) -> list[float] | None:
    """One typeperf sample of `counter` - the no-PowerShell-cmdlet fallback
    (Get-Counter can fail on a counter typeperf still serves)."""
    if os.name != "nt":
        return None
    try:
        done = subprocess.run(["typeperf", counter, "-sc", "1"],
                              capture_output=True, text=True,
                              timeout=_TIMEOUT_S, stdin=subprocess.DEVNULL,
                              creationflags=_NO_WINDOW)
    except Exception:                                                    # noqa: BLE001
        return None
    if done.returncode != 0:
        return None
    return _numbers(done.stdout)


def read_thermal_zones() -> list[float] | None:
    """Board thermal-zone temperatures in Celsius, zone order stable (sorted by
    counter instance path). Get-Counter reports Kelvin; the conversion is here.
    None when neither reader answers."""
    script = ("@((Get-Counter -ErrorAction Stop "
              "'\\Thermal Zone Information(*)\\Temperature')"
              ".CounterSamples | Sort-Object Path | ForEach-Object "
              "{[math]::Round($_.CookedValue - 273.15, 1)})"
              " | ConvertTo-Json -Compress")
    rows = _ps_json(script)
    if rows is not None:
        try:
            return [float(v) for v in rows]
        except (TypeError, ValueError):
            return None
    raw = _typeperf("\\Thermal Zone Information(*)\\Temperature")
    if raw is None:
        return None
    try:
        return [round(float(v) - 273.15, 1) for v in raw]
    except (TypeError, ValueError):
        return None


def read_cpu_performance() -> dict | None:
    """{"performance_pct", "load_pct"}: `% Processor Performance` (rated-speed
    share - over 100 is turbo, under 90 sustained under load is throttling) and
    `% Processor Time` (busy share) for the _Total instance, one Get-Counter."""
    script = ("(Get-Counter -ErrorAction Stop "
              "'\\Processor Information(_Total)\\% Processor Performance',"
              "'\\Processor(_Total)\\% Processor Time').CounterSamples "
              "| Select-Object Path,CookedValue | ConvertTo-Json -Compress")
    out: dict = {"performance_pct": None, "load_pct": None}
    for row in _ps_json(script) or []:
        if not isinstance(row, dict):
            continue
        path = str(row.get("Path") or "").lower()
        try:
            value = float(row.get("CookedValue"))
        except (TypeError, ValueError):
            continue
        if "processor performance" in path:
            out["performance_pct"] = round(value, 1)
        elif "processor time" in path:
            out["load_pct"] = round(min(max(value, 0.0), 100.0), 1)
    if out["performance_pct"] is None and out["load_pct"] is None:
        return None
    return out


def read_physical_disks() -> list[dict] | None:
    """One dict per physical disk: name (the friendly/model name), health and
    operational status strings, media type, size in GB."""
    script = ("Get-PhysicalDisk | Select-Object "
              "@{n='Name';e={\"$($_.FriendlyName)\"}},"
              "@{n='Health';e={\"$($_.HealthStatus)\"}},"
              "@{n='Operational';e={($_.OperationalStatus | ForEach-Object "
              "{\"$_\"}) -join '/'}},"
              "@{n='Media';e={\"$($_.MediaType)\"}},"
              "@{n='SizeGB';e={[math]::Round($_.Size / 1GB, 1)}}"
              " | ConvertTo-Json -Compress")
    rows = _ps_json(script)
    if rows is None:
        return None
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            size_gb = float(row.get("SizeGB"))
        except (TypeError, ValueError):
            size_gb = None
        out.append({"name": str(row.get("Name") or ""),
                    "health": str(row.get("Health") or ""),
                    "operational": str(row.get("Operational") or ""),
                    "media": str(row.get("Media") or ""),
                    "size_gb": size_gb})
    return out


def read_volumes() -> list[dict] | None:
    """{"drive", "free_gb"} per fixed (DriveType=3) volume."""
    script = ("Get-CimInstance Win32_LogicalDisk -Filter \"DriveType=3\" "
              "| Select-Object DeviceID,"
              "@{n='FreeGB';e={[math]::Round($_.FreeSpace / 1GB, 1)}}"
              " | ConvertTo-Json -Compress")
    rows = _ps_json(script)
    if rows is None:
        return None
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        drive = str(row.get("DeviceID") or "")
        try:
            free_gb = float(row.get("FreeGB"))
        except (TypeError, ValueError):
            free_gb = None
        if drive:
            out.append({"drive": drive, "free_gb": free_gb})
    return out


def read_event_counts(hours: float) -> dict | None:
    """{"<provider>/<id>": count} per EVENT_WATCH pair over the last `hours` -
    the WHEA-Logger entry (no id) is keyed `<provider>/*`. Counts only: the
    query selects no message text."""
    try:
        hours = float(hours)
    except (TypeError, ValueError):
        return None
    pairs = ", ".join(f"@('{p}',{'$null' if i is None else int(i)})"
                      for p, i in EVENT_WATCH)
    script = (
        "$ErrorActionPreference='SilentlyContinue';"
        f"$s=(Get-Date).AddHours(-{hours});"
        f"$w=@({pairs});"
        "$w | ForEach-Object {"
        "$h=@{LogName='System';StartTime=$s;ProviderName=$_[0]};"
        "if($null -ne $_[1]){$h.Id=$_[1]};"
        "$n=@(Get-WinEvent -FilterHashtable $h).Count;"
        "[pscustomobject]@{Provider=\"$($_[0])\";Id=$_[1];Count=[int]$n}"
        "} | ConvertTo-Json -Compress")
    rows = _ps_json(script)
    if rows is None:
        return None
    out = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        provider = str(row.get("Provider") or "")
        if not provider:
            continue
        eid = row.get("Id")
        key = f"{provider}/*" if eid is None else f"{provider}/{int(eid)}"
        try:
            out[key] = int(row.get("Count") or 0)
        except (TypeError, ValueError):
            out[key] = 0
    return out


def read_uptime_and_last_boot() -> dict | None:
    """{"last_boot": iso, "uptime_h": hours} from Win32_OperatingSystem."""
    script = ("$o = Get-CimInstance Win32_OperatingSystem;"
              "[pscustomobject]@{LastBoot=$o.LastBootUpTime.ToString('o');"
              "UptimeH=[math]::Round(((Get-Date) - $o.LastBootUpTime)"
              ".TotalHours, 2)} | ConvertTo-Json -Compress")
    rows = _ps_json(script)
    if not rows or not isinstance(rows[0], dict):
        return None
    row = rows[0]
    try:
        uptime_h = float(row.get("UptimeH"))
    except (TypeError, ValueError):
        uptime_h = None
    return {"last_boot": str(row.get("LastBoot") or "") or None,
            "uptime_h": uptime_h}


def read_fan_count() -> int | None:
    """The Win32_Fan instance count - 0 on most desktops (they expose no fan
    objects); None only when the query itself fails."""
    out = _ps("@(Get-CimInstance Win32_Fan -ErrorAction SilentlyContinue).Count")
    if out is None:
        return None
    try:
        return int(out.strip().splitlines()[0])
    except (IndexError, ValueError):
        return None


def battery_health_pct(design_mwh, full_charge_mwh):
    """round(full_charge / design * 100) - the wear number powercfg's report
    implies (57,488 design against 50,481 full-charge is about 88%). None when
    either side is missing or zero - never 0, never a raise."""
    try:
        design, full = float(design_mwh), float(full_charge_mwh)
        if design <= 0:
            return None
        return int(round(full / design * 100))
    except (TypeError, ValueError):
        return None


def _report_capacities(state_dir) -> tuple:
    """(design_mwh, full_charge_mwh) out of `powercfg /batteryreport /xml`
    written under state_dir. (None, None) on any failure - a desktop's report
    carries no battery and a missing parse is "unknown", not a crash."""
    if os.name != "nt" or not state_dir:
        return None, None
    path = Path(state_dir) / "batteryreport.xml"
    try:
        done = subprocess.run(
            ["powercfg", "/batteryreport", "/output", str(path), "/xml"],
            capture_output=True, text=True, timeout=_TIMEOUT_S,
            stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except Exception:                                                    # noqa: BLE001
        return None, None
    if done.returncode != 0:
        return None, None
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return None, None
    found = {}
    for el in root.iter():
        tag = el.tag.rsplit("}", 1)[-1]
        if tag in ("DesignCapacity", "FullChargeCapacity") and el.text:
            try:
                found[tag] = float(el.text.strip())
            except ValueError:
                pass
    return found.get("DesignCapacity"), found.get("FullChargeCapacity")


def read_battery(state_dir=None) -> dict | None:
    """One battery dict: charge_pct, status (Win32_Battery BatteryStatus),
    design/full-charge mWh and battery_health_pct from the powercfg report,
    cycle_count the literal "unknown" (Windows does not report it). None when
    no Win32_Battery answers - a desktop's honest "no battery"."""
    rows = _ps_json("Get-CimInstance Win32_Battery -ErrorAction Stop "
                    "| Select-Object "
                    "@{n='Charge';e={$_.EstimatedChargeRemaining}},"
                    "@{n='Status';e={$_.BatteryStatus}}"
                    " | ConvertTo-Json -Compress")
    if not rows or not isinstance(rows[0], dict):
        return None
    row = rows[0]
    design, full = _report_capacities(state_dir)
    try:
        status = float(row.get("Status"))
        status = int(status)
    except (TypeError, ValueError):
        status = None
    try:
        charge = float(row.get("Charge"))
    except (TypeError, ValueError):
        charge = None
    return {"charge_pct": charge, "status": status,
            "design_mwh": design, "full_charge_mwh": full,
            "battery_health_pct": battery_health_pct(design, full),
            "cycle_count": "unknown"}


def read_power_line() -> str | None:
    """PowerLineStatus as "ac" or "battery" (SystemInformation.PowerStatus
    wraps GetSystemPowerStatus); None when the read fails or says Unknown."""
    out = _ps("Add-Type -AssemblyName System.Windows.Forms -ErrorAction Stop;"
              "[System.Windows.Forms.SystemInformation]::PowerStatus"
              ".PowerLineStatus")
    if out is None:
        return None
    try:
        text = out.strip().splitlines()[0].strip().lower()
    except IndexError:
        return None
    return {"online": "ac", "offline": "battery"}.get(text)


def read_nvidia() -> dict | None:
    """One nvidia-smi query row: temperature_c, power_w, clocks_mhz, util_pct,
    memory_used_mib, throttle_reasons. The fan is not queried (it reads N/A on
    laptops anyway). None when nvidia-smi is absent or fails."""
    if not device_power.gpu_probe_allowed():
        return None
    try:
        done = subprocess.run(
            ["nvidia-smi",
             "--query-gpu=temperature.gpu,power.draw,clocks.gr,"
             "utilization.gpu,memory.used,clocks_throttle_reasons.active",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=_TIMEOUT_S,
            stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except Exception:                                                    # noqa: BLE001
        return None
    if done.returncode != 0 or not done.stdout.strip():
        return None

    def num(value):
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    try:
        fields = [f.strip() for f in done.stdout.splitlines()[0].split(",")]
        return {"temperature_c": num(fields[0]), "power_w": num(fields[1]),
                "clocks_mhz": num(fields[2]), "util_pct": num(fields[3]),
                "memory_used_mib": num(fields[4]),
                "throttle_reasons": fields[5] or None}
    except IndexError:
        return None


def read_chassis_types() -> list[int] | None:
    """Win32_SystemEnclosure ChassisTypes as ints - the enclosure's own answer
    to "is this a portable" (hardware_profile.LAPTOP_CHASSIS is the rule)."""
    rows = _ps_json("Get-CimInstance Win32_SystemEnclosure -ErrorAction Stop "
                    "| Select-Object ChassisTypes | ConvertTo-Json -Compress")
    if not rows or not isinstance(rows[0], dict):
        return None
    raw = rows[0].get("ChassisTypes")
    if not isinstance(raw, (list, tuple)):
        raw = [raw]
    out = []
    for value in raw:
        try:
            out.append(int(value))
        except (TypeError, ValueError):
            continue
    return out or None


def read_charge_limit() -> str:
    """The battery charge-limit setting - vendor UI only (FanControl and
    friends), with no unprivileged read and never a write from here. Always
    "unknown"; the row and doctor get one honest place that says so."""
    return "unknown"


def default_seams() -> SimpleNamespace:
    """The real seams. tests_loop/test_hardware_health.py injects its own -
    nothing here runs at import time."""
    return SimpleNamespace(read_thermal_zones=read_thermal_zones,
                           read_cpu_performance=read_cpu_performance,
                           read_physical_disks=read_physical_disks,
                           read_volumes=read_volumes,
                           read_event_counts=read_event_counts,
                           read_uptime_and_last_boot=read_uptime_and_last_boot,
                           read_fan_count=read_fan_count,
                           read_battery=read_battery,
                           read_power_line=read_power_line,
                           read_nvidia=read_nvidia,
                           gpu_probe_allowed=device_power.gpu_probe_allowed,
                           read_chassis_types=read_chassis_types,
                           read_charge_limit=read_charge_limit)
