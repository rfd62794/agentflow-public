"""hardware_health: unprivileged wear-and-heat telemetry for the install's host
(Hardware_Health_Sensors_Directive, phase 1).

`sample(settings, seams, now)` reads the hardware_health_io seams into one row
(board thermal zones in C, CPU performance/load, physical-disk health, volume
free space, 7-day event counts, uptime, fan count) - every seam fail-soft, so
a missing or hostile reader lands as None and prints "unknown", never an
exception. `record` appends the row to the `hardware-health` ledger through
ledgers.append; `assess(row, thresholds)` turns a row into findings
({id, severity ok|warn|fail, message}) - pure given the row.

The findings: `thermal_zones` (any zone over [hardware] zone_temp_warn_c /
zone_temp_fail_c - zones are board zones, never "CPU temperature"),
`cpu_throttle` (% Processor Performance under 90 for 3 consecutive samples
while load is over 50% - the real harm signal, heat or power limit),
`disk_health` (per disk: Warning -> warn, anything not Healthy -> fail),
`free_gb` (per volume under free_gb_warn_c/free_gb_fail_c),
`unexpected_shutdowns` (Kernel-Power 41 + EventLog 6008 within 7 days -
"unexpected or power-cut", a deliberate power-off reads identically),
`hardware_errors` (WHEA-Logger or disk error ids present in the window), plus
`cpu_perf`, `fans` and `uptime` info rows.

Thresholds are the resolved device profile (hardware_profile.resolve), not one
flat set; explicit [hardware] keys still win. The laptop seams, their row
normalisers and the battery_health / ac_power / gpu_thermal findings live in
hardware_laptop.py.

Privacy: counts and numbers only - no event message text, no usernames, no
paths land in the row.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta
from pathlib import Path

from agentflow_loop import hardware_laptop, hardware_profile, ledgers
from agentflow_loop.hardware_laptop import _probes_from_row  # noqa: F401  (doctor imports it here)

#: The ledger file ledgers.append resolves under state_dir (the registry owns
#: the relpath; this literal is the writer the test_registry_complete scan
#: needs to find here).
SAMPLES_FILENAME = "hardware-health.jsonl"
LEDGER_NAME = "hardware-health"
RETENTION_DAYS = 30

#: The pace stamp maybe_sample consults - one read of the iso inside decides
#: whether this attention pass samples or not.
STAMP_FILE = "hardware-health.stamp"

EVENT_HOURS = 24 * 7          # the 7-day event-count window

THROTTLE_PERF_PCT = 90.0      # % Processor Performance under this = limited
THROTTLE_LOAD_PCT = 50.0      # while load is above this
THROTTLE_SAMPLES = 3          # this many consecutive qualifying samples warn

#: The readers' combined ceiling per sample: each seam carries a hard 20 s
#: timeout, and a dozen hung reads would far over-run the attention level's
#: own hard stop - past this budget the rest of the row stays "unknown".
SAMPLE_BUDGET_S = 60.0

#: [hardware] section defaults (config passes the section through untouched).
DEFAULTS = {
    "enabled": True,
    "interval_minutes": 60,
    "zone_temp_warn_c": 80,
    "zone_temp_fail_c": 90,
    "free_gb_warn": 50,
    "free_gb_fail": 20,
    "unexpected_shutdowns_warn_7d": 1,
}


def _config(settings) -> dict:
    """The [hardware] section over DEFAULTS - permissive like [profile]:
    unknown keys pass through, a non-dict or absent section is the defaults."""
    raw = getattr(settings, "hardware", None)
    out = dict(DEFAULTS)
    if isinstance(raw, dict):
        out.update(raw)
    return out


def profile(settings, row=None) -> hardware_profile.Profile:
    """The resolved device profile for this install: a valid [hardware]
    device_class override wins, else detection over the sample row's probe
    evidence (the latest ledgered row when `row` is not given)."""
    if row is None:
        row = latest(settings)
    return hardware_profile.resolve(settings, _probes_from_row(row))


def thresholds(settings, row=None) -> dict:
    """assess()'s thresholds argument: the resolved device profile mapped onto
    the keys the findings read, with every explicit [hardware] key applied
    last - explicit config always beats the profile, under either the profile
    names or the phase-1 zone_temp_*/free_gb_* spellings."""
    return hardware_laptop.profile_thresholds(
        profile(settings, row), getattr(settings, "hardware", None), DEFAULTS)


def _num(cfg: dict, key: str):
    try:
        return float(cfg.get(key, DEFAULTS[key]))
    except (TypeError, ValueError, KeyError):
        return float(DEFAULTS[key])


def _call(seams, name, *args):
    """One seam call, fail-soft: a missing seam or a raising reader is None,
    never an exception - the posture every probe here shares."""
    fn = getattr(seams, name, None)
    if fn is None:
        return None
    try:
        return fn(*args)
    except Exception:                                                    # noqa: BLE001
        return None


def _float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# --- row normalisation (hostile-seam-proof: garbage in -> None out) -------------

def _norm_zones(raw) -> dict | None:
    """[celsius, ...] -> {"zone0": t, ...}. Board zones, not the CPU package."""
    if not isinstance(raw, (list, tuple)):
        return None
    out = {}
    for i, value in enumerate(raw):
        t = _float(value)
        if t is None:
            return None                     # one garbage zone poisons the read
        out[f"zone{i}"] = t
    return out or None


def _norm_perf(raw) -> tuple:
    """(performance_pct, load_pct) - each None when its counter is absent."""
    perf = load = None
    if isinstance(raw, dict):
        perf = _float(raw.get("performance_pct"))
        load = _float(raw.get("load_pct"))
    else:
        perf = _float(raw)                  # a bare number = performance only
    return perf, load


def _norm_disks(raw) -> list | None:
    if not isinstance(raw, (list, tuple)):
        return None
    out = []
    for d in raw:
        if not isinstance(d, dict):
            return None
        out.append({"name": str(d.get("name") or ""),
                    "health": str(d.get("health") or ""),
                    "operational": str(d.get("operational") or ""),
                    "media": str(d.get("media") or ""),
                    "size_gb": _float(d.get("size_gb"))})
    return out


def _norm_volumes(raw) -> list | None:
    if not isinstance(raw, (list, tuple)):
        return None
    out = []
    for v in raw:
        if not isinstance(v, dict):
            return None
        out.append({"drive": str(v.get("drive") or ""),
                    "free_gb": _float(v.get("free_gb"))})
    return out


def _norm_events(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    out = {}
    for key, count in raw.items():
        n = _float(count)
        if n is None:
            return None
        out[str(key)] = int(n)
    return out


def _norm_int(raw):
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _unexpected(events: dict | None):
    """Kernel-Power 41 + EventLog 6008 over the window; None when the event
    read itself failed (unknown, never 0)."""
    if events is None:
        return None
    total = 0
    found = False
    for key, count in events.items():
        if key == "Microsoft-Windows-Kernel-Power/41" or key == "EventLog/6008":
            total += count
            found = True
    return total if found else None


def _error_events(events: dict | None):
    """(whea, disk) hardware-error counts; (None, None) when the read failed."""
    if events is None:
        return None, None
    whea = disk = 0
    for key, count in events.items():
        if key == "Microsoft-Windows-WHEA-Logger/*":
            whea += count
        elif key.startswith("disk/"):
            disk += count
    return whea, disk


# --- the sample -----------------------------------------------------------------

def _history(settings) -> list:
    """Prior ledger rows, oldest first - the throttle streak's evidence. []
    when the ledger is missing or corrupt (a corrupt file cannot ground a
    streak, and a read failure must never break the sample)."""
    state_dir = getattr(settings, "state_dir", None)
    if state_dir is None:
        return []
    try:
        records, _bad = ledgers.read(state_dir, LEDGER_NAME)
    except Exception:                                                    # noqa: BLE001
        return []
    return [r for r in records if isinstance(r, dict)]


def _qualifies(row) -> bool | None:
    """Does this row show throttling? True = perf under 90 with load over 50,
    False = both read and the condition does not hold, None = either reading
    unknown (unknowns neither build nor break a streak - "could not look" is
    not "not throttling")."""
    perf = _float(row.get("cpu_perf_pct") if isinstance(row, dict) else None)
    load = _float(row.get("cpu_load_pct") if isinstance(row, dict) else None)
    if perf is None or load is None:
        return None
    return perf < THROTTLE_PERF_PCT and load > THROTTLE_LOAD_PCT


def _throttle_streak(history: list, row: dict) -> int:
    """Consecutive throttling samples ending at `row`: the current row must
    qualify, then prior rows count back while they qualify. A disproving row
    (both values known, condition false) resets; an unknown one is skipped."""
    if _qualifies(row) is not True:
        return 0
    streak = 1
    for past in reversed(history):
        q = _qualifies(past)
        if q is False:
            break
        if q is True:
            streak += 1
    return streak


def sample(settings, seams, now) -> dict:
    """One hardware-health row. Every reader is fail-soft; a sensor that cannot
    be read lands as None and reports "unknown" downstream. `now` is stamped
    by ledgers.append's envelope on write, so the row carries no ts of its own.
    """
    t0 = time.monotonic()
    row: dict = {}

    def probe(name, *args):
        if time.monotonic() - t0 > SAMPLE_BUDGET_S:
            return None                         # over budget: the rest stay unknown
        return _call(seams, name, *args)

    row["zones_c"] = _norm_zones(probe("read_thermal_zones"))
    perf, load = _norm_perf(probe("read_cpu_performance"))
    row["cpu_perf_pct"] = perf
    row["cpu_load_pct"] = load
    row["disks"] = _norm_disks(probe("read_physical_disks"))
    row["volumes"] = _norm_volumes(probe("read_volumes"))
    row["events_7d"] = _norm_events(probe("read_event_counts", EVENT_HOURS))
    row["unexpected_or_power_cut_7d"] = _unexpected(row["events_7d"])
    boot = probe("read_uptime_and_last_boot")
    if isinstance(boot, dict):
        row["last_boot"] = str(boot.get("last_boot") or "") or None
        row["uptime_h"] = _float(boot.get("uptime_h"))
    else:
        row["last_boot"] = None
        row["uptime_h"] = None
    row["fans"] = _norm_int(probe("read_fan_count"))
    hardware_laptop.sample_laptop(row, settings, probe)
    row["throttle_streak"] = _throttle_streak(_history(settings), row)
    return row


def record(settings, seams, now) -> dict:
    """sample() + append to the hardware-health ledger (evidence lost is never
    a crash - the append posture is ledgers.append's own)."""
    row = sample(settings, seams, now)
    try:
        ledgers.append(getattr(settings, "state_dir", None), LEDGER_NAME, row,
                       now=now)
    except Exception:                                                    # noqa: BLE001
        pass
    return row


def latest(settings) -> dict | None:
    """The newest ledgered row, or None when none exists / cannot be read."""
    history = _history(settings)
    return history[-1] if history else None


def rotate(state_dir, now) -> dict:
    """Drop hardware-health.jsonl lines older than RETENTION_DAYS (the same
    atomic-rewrite posture as machine_sampler.rotate). {"kept","dropped"} on
    success, {} when the file cannot be read."""
    try:
        path = Path(state_dir) / SAMPLES_FILENAME
        cutoff = now - timedelta(days=RETENTION_DAYS)
        kept, dropped = [], 0
        for line in path.read_text(encoding="utf-8",
                                   errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                ts = datetime.fromisoformat(json.loads(line).get("ts", ""))
            except (ValueError, AttributeError):
                dropped += 1
                continue
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=cutoff.tzinfo)
            if ts >= cutoff:
                kept.append(line)
            else:
                dropped += 1
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text("\n".join(kept) + ("\n" if kept else ""),
                       encoding="utf-8")
        os.replace(tmp, path)
        return {"kept": len(kept), "dropped": dropped}
    except (OSError, ValueError):
        return {}


# --- the interval gate (the pulse attention level's hook) -------------------------


def _stamp(path: Path):
    try:
        text = path.read_text(encoding="utf-8").strip()
        return datetime.fromisoformat(text)
    except (OSError, ValueError, AttributeError):
        return None


def maybe_sample(settings, now=None, *, seams=None):
    """The attention level's call: at most once per [hardware]
    interval_minutes, paced by the stamp file under state_dir (never a new
    resident process). None when disabled, not due, or state_dir is unset; the
    row otherwise. The stamp is written after the attempt either way - a
    broken reader retries next interval, not next pass."""
    cfg = _config(settings)
    try:
        if not bool(cfg.get("enabled", True)):
            return None
    except Exception:                                                    # noqa: BLE001
        return None
    state_dir = getattr(settings, "state_dir", None)
    if state_dir is None:
        return None
    now = now or datetime.now().astimezone()
    stamp_path = Path(state_dir) / STAMP_FILE
    last = _stamp(stamp_path)
    if last is not None:
        if last.tzinfo is None and now.tzinfo is not None:
            last = last.replace(tzinfo=now.tzinfo)
        if now - last < timedelta(minutes=_num(cfg, "interval_minutes")):
            return None
    if seams is None:
        from agentflow_loop import hardware_health_io
        seams = hardware_health_io.default_seams()
    try:
        row = record(settings, seams, now)
    except Exception:                                                    # noqa: BLE001
        row = None
    try:
        stamp_path.write_text(now.isoformat(timespec="seconds"),
                              encoding="utf-8")
    except OSError:
        pass
    try:
        rotate(state_dir, now)
    except Exception:                                                    # noqa: BLE001
        pass
    return row


# --- findings ---------------------------------------------------------------------

def _finding(fid, severity, message) -> dict:
    return {"id": fid, "severity": severity, "message": message}


def assess(row, thresholds) -> list:
    """One finding per aspect: {id, severity ok|warn|fail, message}. A sensor
    that did not read is an ok "unknown", never a fail."""
    t = dict(DEFAULTS)
    if isinstance(thresholds, dict):
        t.update(thresholds)
    warn_c = _num(t, "zone_temp_warn_c")
    fail_c = _num(t, "zone_temp_fail_c")
    free_warn = _num(t, "free_gb_warn")
    free_fail = _num(t, "free_gb_fail")
    unexp_warn = _num(t, "unexpected_shutdowns_warn_7d")
    out: list[dict] = []
    row = row if isinstance(row, dict) else {}

    zones = row.get("zones_c")
    if zones is None:
        out.append(_finding("thermal_zones", "ok",
                            "thermal zones: unknown"))
    else:
        hot = [(name, t_) for name, t_ in sorted(zones.items())
               if isinstance(t_, (int, float)) and t_ >= warn_c]
        if not hot:
            temps = ", ".join(f"{n} {v}C" for n, v in sorted(zones.items()))
            out.append(_finding(
                "thermal_zones", "ok",
                f"thermal zones: {temps or 'none'} "
                f"(board zones, not the CPU package; warn at {warn_c:g}C)"))
        for name, temp in hot:
            sev = "fail" if temp >= fail_c else "warn"
            out.append(_finding(
                "thermal_zones", sev,
                f"thermal zone {name} reads {temp:g}C (board zone, not the "
                f"CPU package) - {sev} line is "
                f"{fail_c if sev == 'fail' else warn_c:g}C"))

    perf = _float(row.get("cpu_perf_pct"))
    load = _float(row.get("cpu_load_pct"))
    if perf is None:
        out.append(_finding("cpu_perf", "ok",
                            "cpu performance: unknown"
                            + (f" (load {load:g}%)" if load is not None else "")))
    else:
        out.append(_finding(
            "cpu_perf", "ok",
            f"cpu performance: {perf:g}% of rated speed"
            + (f" (load {load:g}%)" if load is not None else "")
            + (" - above 100% is turbo" if perf > 100 else "")))
    streak = _norm_int(row.get("throttle_streak")) or 0
    if streak >= THROTTLE_SAMPLES:
        out.append(_finding(
            "cpu_throttle", "warn",
            f"% Processor Performance has sat under {THROTTLE_PERF_PCT:g}% for "
            f"{streak} consecutive samples while load is above "
            f"{THROTTLE_LOAD_PCT:g}% - the CPU is throttling (heat or power "
            "limit)"))
    else:
        out.append(_finding("cpu_throttle", "ok",
                            "cpu throttling: none detected"))

    disks = row.get("disks")
    if disks is None:
        out.append(_finding("disk_health", "ok", "physical disks: unknown"))
    elif not disks:
        out.append(_finding("disk_health", "ok", "physical disks: none found"))
    for d in disks or []:
        health = d.get("health") or "unknown"
        name = d.get("name") or "disk"
        size = f", {d['size_gb']:g} GB" if isinstance(d.get("size_gb"), (int, float)) else ""
        media = f" {d['media']}" if d.get("media") else ""
        if health.lower() == "healthy":
            out.append(_finding("disk_health", "ok",
                                f"disk {name}: healthy ({media.strip() or 'disk'}"
                                f"{size})"))
        elif health.lower() == "warning":
            out.append(_finding("disk_health", "warn",
                                f"disk {name}: HealthStatus Warning"
                                f" ({d.get('operational') or 'operational'})"
                                f" - check it before it fails"))
        else:
            out.append(_finding("disk_health", "fail",
                                f"disk {name}: HealthStatus {health} - drive "
                                "failure risk; back up and replace"))

    volumes = row.get("volumes")
    if volumes is None:
        out.append(_finding("free_gb", "ok", "volume free space: unknown"))
    else:
        low = [v for v in volumes
               if isinstance(v.get("free_gb"), (int, float))
               and v["free_gb"] < free_warn]
        for v in low:
            sev = "fail" if v["free_gb"] < free_fail else "warn"
            out.append(_finding(
                "free_gb", sev,
                f"volume {v.get('drive') or '?'} has {v['free_gb']:g} GB free "
                f"- under the {sev} line "
                f"({free_fail if sev == 'fail' else free_warn:g} GB)"))
        if not low:
            lowest = [v for v in volumes
                      if isinstance(v.get("free_gb"), (int, float))]
            detail = (f"lowest {min(v['free_gb'] for v in lowest):g} GB free"
                      if lowest else "no fixed volumes")
            out.append(_finding("free_gb", "ok",
                                f"volumes: {detail} (warn under "
                                f"{free_warn:g} GB)"))

    unexp = _norm_int(row.get("unexpected_or_power_cut_7d")) \
        if row.get("unexpected_or_power_cut_7d") is not None else None
    if unexp is None:
        out.append(_finding("unexpected_shutdowns", "ok",
                            "unexpected or power-cut shutdowns (7d): unknown"))
    elif unexp >= unexp_warn:
        out.append(_finding(
            "unexpected_shutdowns", "warn",
            f"{unexp} unexpected or power-cut shutdown(s) in the last 7 days "
            "(Kernel-Power 41 / EventLog 6008 - a deliberate power-off looks "
            "identical)"))
    else:
        out.append(_finding("unexpected_shutdowns", "ok",
                            "unexpected or power-cut shutdowns (7d): "
                            f"{unexp}"))

    whea, diskerr = _error_events(row.get("events_7d"))
    if whea is None:
        out.append(_finding("hardware_errors", "ok",
                            "hardware error events (7d): unknown"))
    elif whea or diskerr:
        out.append(_finding(
            "hardware_errors", "warn",
            f"{whea} WHEA-Logger and {diskerr} disk error event(s) in the last "
            "7 days - hardware is reporting errors"))
    else:
        out.append(_finding("hardware_errors", "ok",
                            "hardware error events (7d): none"))

    fans = row.get("fans")
    if fans is None:
        out.append(_finding("fans", "ok", "fans: unknown"))
    elif fans == 0:
        out.append(_finding("fans", "ok",
                            "fans: none reported (most desktops expose no "
                            "Win32_Fan objects)"))
    else:
        out.append(_finding("fans", "ok", f"fans: {fans}"))

    uptime = _float(row.get("uptime_h"))
    if uptime is None:
        out.append(_finding("uptime", "ok", "uptime: unknown"))
    else:
        out.append(_finding(
            "uptime", "ok",
            f"uptime: {uptime:g} h"
            + (f" (last boot {row['last_boot']})" if row.get("last_boot") else "")))

    out.extend(hardware_laptop.laptop_findings(row, t, warn_c, fail_c))
    return out


# --- doctor ----------------------------------------------------------------------


def doctor_checks(settings, *, now=None) -> list:
    """The doctor `hardware:` block - one row per assess() finding; a missing
    reading (or a missing sensor inside one) is ok, never a fail."""
    row = latest(settings)
    if row is None:
        return [(True, "hardware: sample: no reading yet")]
    return [(f["severity"] == "ok", f"hardware: {f['id']}: {f['message']}")
            for f in assess(row, thresholds(settings, row))]
