"""Fail-soft readers for the janitor pace inputs. The only file read is the
machine-samples.jsonl tail; the only subprocesses are resources.py's and
hardware_health_io.read_volumes' existing probes."""
from __future__ import annotations

import json
import tempfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import disk_pressure as dp

TAIL_BYTES = 64 * 1024
SAMPLE_MAX_AGE_S = 180.0
CLOCK_SKEW_S = 600.0          # a row up to 10 min 'in the future' is clock skew, still fresh
FOREGROUND_CPU_PCT = 2.0
IGNORED_CATEGORIES = {"harness", "other"}

def default_tail(path, max_bytes=TAIL_BYTES):
    """The last max_bytes of path as text; None on any read failure."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - int(max_bytes)), 0)
            raw = fh.read()
        if size > max_bytes:
            raw = raw.split(b"\n", 1)[-1]
        return raw.decode("utf-8", errors="replace")
    except (OSError, TypeError, ValueError):
        return None

def _seam(seams, *names):
    for name in names:
        fn = getattr(seams, name, None) if seams is not None else None
        if callable(fn):
            return fn
    return None

def _call0(seams, names, fallback=None):
    names = names if isinstance(names, (tuple, list)) else (names,)
    fn = _seam(seams, *names)
    try:
        return fn() if fn is not None else fallback() if fallback is not None else None
    except Exception:                                                    # noqa: BLE001
        return None

def _resolve(seams, path):
    fn = _seam(seams, "resolve_path", "resolve", "real_path", "realpath")
    try:
        return fn(path) if fn is not None else Path(path).resolve()
    except Exception:                                                    # noqa: BLE001
        return path

def _worktrees_root(settings, seams):
    fn = _seam(seams, "worktrees_root")
    try:
        from agentflow_loop import kill
        return fn() if fn is not None else kill._worktrees_root(settings)
    except Exception:                                                    # noqa: BLE001
        return None

def _uv_cache_dir(seams):
    fn = _seam(seams, "uv_cache_dir")
    try:
        from agentflow_loop import janitor_caches
        return fn() if fn is not None else janitor_caches.uv_cache_dir_default()
    except Exception:                                                    # noqa: BLE001
        return None

def _drive_of(path) -> str:
    """A stable volume key; one-letter Windows drives render as 'C:'."""
    if path in (None, ""):
        return ""
    try:
        drive = dp.volume_for(path) or Path(path).anchor
        drive = str(drive or "").strip()
    except (TypeError, ValueError):
        return ""
    if not drive:
        text = str(path).strip()
        drive = text if len(text) <= 3 else ""
    if drive == "/":
        return drive
    drive = drive.rstrip("/\\")
    if len(drive) == 2 and drive.endswith(":") and drive[0].isalpha():
        return drive[0].upper() + ":"
    if len(drive) == 1 and drive.isalpha():
        return drive.upper() + ":"
    return drive

def _pace_cfg(settings) -> dict:
    raw = getattr(settings, "janitor", None) or {}
    get = raw.get if isinstance(raw, dict) else (lambda k, d=None: getattr(raw, k, d))
    pace = get("pace", {})
    return pace if isinstance(pace, dict) else {}

def _volume_paths(settings, seams) -> list:
    """state, workspace, resolved worktrees root, temp, uv cache and extras."""
    paths = [getattr(settings, "state_dir", None), getattr(settings, "workspace", None)]
    root = _worktrees_root(settings, seams)
    if root:
        paths.append(_resolve(seams, root))
    temp = _call0(seams, ("temp_root", "temp_dir"), fallback=lambda: Path(tempfile.gettempdir()))
    uv = _uv_cache_dir(seams)
    paths += [p for p in (temp, uv) if p]
    extras = _pace_cfg(settings).get("volumes", [])
    if isinstance(extras, (str, bytes)):
        extras = [extras]
    for item in extras if isinstance(extras, (list, tuple)) else []:
        if isinstance(item, dict):
            item = item.get("path") or item.get("volume") or item.get("drive")
        if item:
            paths.append(item)
    return paths

def _volume_reader(seams):
    fn = _seam(seams, "volume_reader", "read_volumes")
    if fn is not None:
        return fn
    disk = _seam(seams, "disk_free_gb")              # janitor_disk's fn(volume) -> table
    if disk is not None:
        return lambda: disk(None)
    try:
        from agentflow_loop import hardware_health_io
        return hardware_health_io.read_volumes
    except Exception:                                                    # noqa: BLE001
        return None

def _volumes(settings, seams) -> list[dict] | None:
    try:
        cfg = dp.config(settings)
    except Exception:                                                    # noqa: BLE001
        cfg = {"ok_gb": dp.FALLBACK_OK_GB,
               "aggressive_gb": (dp.FALLBACK_OK_GB + dp.FALLBACK_CRITICAL_GB) / 2,
               "critical_gb": dp.FALLBACK_CRITICAL_GB}
    reader, table = _volume_reader(seams), None
    if reader is not None:
        try:
            table = reader()
        except Exception:                                                # noqa: BLE001
            table = None
    rows, seen = [], set()
    for path in _volume_paths(settings, seams):
        drive = _drive_of(path)
        if not drive or drive.lower() in seen:
            continue
        seen.add(drive.lower())
        free = dp.free_gb(drive, lambda _v: table)
        rows.append({"drive": drive, "free_gb": free, "tier": dp.tier(free, cfg)})
    return rows or None

def _parse_dt(value):
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None

def _age_s(stamp, now):
    if stamp is None or not isinstance(now, datetime):
        return None
    try:
        if stamp.tzinfo is None and now.tzinfo is not None:
            stamp = stamp.replace(tzinfo=now.tzinfo)
        elif stamp.tzinfo is not None and now.tzinfo is None:
            stamp = stamp.astimezone().replace(tzinfo=None)
        return (now - stamp).total_seconds()
    except (TypeError, ValueError, OverflowError):
        return None

def _tail_text(settings, seams):
    root = getattr(settings, "state_dir", None)
    if not root:
        return None
    path = Path(root) / "machine-samples.jsonl"
    fn = _seam(seams, "tail_file", "read_tail", "machine_samples_tail", "tail")
    try:
        if fn is not None:
            for args in ((path, TAIL_BYTES), (path,)):
                try:
                    return fn(*args)
                except TypeError:
                    pass
        return default_tail(path, TAIL_BYTES)
    except Exception:                                                    # noqa: BLE001
        return None

def _foreground(settings, now, seams):
    """Fresh sampler categories, or None when absent/corrupt/stale."""
    text = _tail_text(settings, seams)
    if isinstance(text, bytes):
        text = text.decode("utf-8", errors="replace")
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        row = json.loads([ln for ln in text.splitlines() if ln.strip()][-1])
    except (ValueError, IndexError):
        return None
    if not isinstance(row, dict):
        return None
    age = _age_s(_parse_dt(row.get("ts")), now)
    if age is None or age < -CLOCK_SKEW_S or age >= SAMPLE_MAX_AGE_S:
        return None
    cats = set()
    for grp in row.get("groups") if isinstance(row.get("groups"), list) else []:
        if not isinstance(grp, dict):
            continue
        cat = str(grp.get("cat") or "").lower()
        try:
            cpu = float(grp.get("cpu") or 0.0)
        except (TypeError, ValueError):
            cpu = 0.0
        if cat and cat not in IGNORED_CATEGORIES and cpu > FOREGROUND_CPU_PCT:
            cats.add(cat)
    return sorted(cats)

def _power_mode(settings, now, seams):
    fn = _seam(seams, "power_mode", "power_current")
    try:
        if fn is not None:
            for args in ((settings, now), (settings,), ()):
                try:
                    return fn(*args)
                except TypeError:
                    pass
        from agentflow_loop import power
        return power.effective_mode(settings, now)
    except Exception:                                                    # noqa: BLE001
        return None

def _float_or_none(value):
    try:
        return None if isinstance(value, bool) else float(value)
    except (TypeError, ValueError):
        return None

def read_inputs(settings, now, seams=None) -> dict:
    """The decide() input dict; every probe missing or failed reads as None."""
    seams = seams or SimpleNamespace()
    try:
        from agentflow_loop import resources
        free_ram = _call0(seams, ("free_ram", "free_ram_gb"), fallback=resources.free_ram_gb)
        cpu = _call0(seams, ("cpu_pct", "cpu_load_pct"), fallback=resources.cpu_load_pct)
        battery = _call0(seams, "on_battery", fallback=resources.on_battery)
    except Exception:                                                    # noqa: BLE001
        free_ram = cpu = battery = None
    try:
        volumes = _volumes(settings, seams)
    except Exception:                                                    # noqa: BLE001
        volumes = None
    return {"volumes": volumes, "ram_free_gb": _float_or_none(free_ram), "cpu_pct": _float_or_none(cpu),
            "power_mode": _power_mode(settings, now, seams), "foreground": _foreground(settings, now, seams),
            "on_battery": battery if isinstance(battery, bool) else None, "now": now}
