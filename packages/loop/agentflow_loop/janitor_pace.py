"""The janitor's adaptive pace decision (pure).

`decide(inputs, cfg)` turns already-read machine evidence into a Pace. It does
no I/O and never reads a clock: `now` arrives inside `inputs`. The cost-class
table is the single copy child directives 4 and 5 import; an unlisted kind is
heavy so a future expensive kind fails safe.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time

LEVELS = ("quiet", "normal", "busy", "pressure")
CONFIDENCE = ("measured", "partial", "unknown")
CHEAP = frozenset({"ledgers", "git_locks", "ghostbuster", "publish_temp",
                   "devin_store", "main_red", "orphan_processes"})
WALK = frozenset({"verify_dirs", "junction_shells", "resurface", "disk_pressure"})
HEAVY = frozenset({"done_worktrees", "dispatch_worktrees", "review_worktrees",
                   "session_worktrees", "pc_scratch", "pc_report"})
COST_CLASSES = {"cheap": CHEAP, "walk": WALK, "heavy": HEAVY}
DEFAULT_WORK_HOURS = "09:00-17:00"
DEFAULT_WORK_DAYS = (1, 2, 3, 4, 5)          # Monday is 1
DEFAULT_QUIET_CPU_PCT = 35.0
DEFAULT_BUSY_CPU_PCT = 70.0
DEFAULT_RAM_FLOOR_GB = 4.0
DEFAULT_FLOOR_S = 20.0
DEFAULT_CEILING_S = 300.0
#: Hard clamp on `ceiling_s`: whatever [janitor.pace] says, a pass budget never
#: exceeds this, which keeps it well below the flow level's 420 s hard stop.
MAX_CEILING_S = 300.0
FLOW_HARD_STOP_S = 420.0
DEFAULT_PASS_BUDGET_S = 90.0
DEFAULT_MAX_PER_PASS = 20


@dataclass(frozen=True)
class Pace:
    """One pass's pacing decision; floor/ceiling ride along for apply()."""
    level: str
    pass_budget_s: float
    kind_scale: dict[str, float]
    max_per_pass: int
    heavy_allowed: bool
    reasons: list[str]
    confidence: str
    floor_s: float = DEFAULT_FLOOR_S
    ceiling_s: float = DEFAULT_CEILING_S
    static_budget_s: float = DEFAULT_PASS_BUDGET_S
    volumes: list[dict] = field(default_factory=list)


def cost_class(kind: str) -> str:
    """The kind's cost class; unlisted means heavy (fail safe)."""
    for cls, table in COST_CLASSES.items():
        if str(kind or "") in table:
            return cls
    return "heavy"


def _num(value, default=None):
    if isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def section(settings) -> dict:
    """The install's raw [janitor.pace] table (permissive pass-through)."""
    raw = getattr(settings, "janitor", None) or {}
    get = raw.get if isinstance(raw, dict) else (lambda k, d=None: getattr(raw, k, d))
    pace = get("pace", {})
    return dict(pace) if isinstance(pace, dict) else {}


def enabled(settings) -> bool:
    return bool(section(settings).get("enabled", False))


def config(raw=None, static=None) -> dict:
    """Resolve pace knobs over the pass's static budget values; the ceiling is
    always below the flow level's 420 s hard stop."""
    raw = dict(raw) if isinstance(raw, dict) else {}
    if isinstance(raw.get("pace"), dict):
        raw = dict(raw["pace"])
    static = dict(static) if isinstance(static, dict) else {}
    ceiling = max(1.0, min(float(_num(raw.get("ceiling_s"), DEFAULT_CEILING_S)),
                           MAX_CEILING_S))
    floor = min(max(1.0, float(_num(raw.get("floor_s"), DEFAULT_FLOOR_S))), ceiling)
    days = raw.get("work_days", DEFAULT_WORK_DAYS)
    if not isinstance(days, (list, tuple)):
        days = DEFAULT_WORK_DAYS
    clean = []
    for day in days:
        try:
            if 1 <= int(day) <= 7:
                clean.append(int(day))
        except (TypeError, ValueError):
            pass
    hours = raw.get("work_hours", DEFAULT_WORK_HOURS)
    return {"pass_budget_s": _num(static.get("pass_budget_s"), DEFAULT_PASS_BUDGET_S),
            "max_per_pass": int(_num(static.get("max_per_pass"), DEFAULT_MAX_PER_PASS)),
            "quiet_cpu_pct": _num(raw.get("quiet_cpu_pct"), DEFAULT_QUIET_CPU_PCT),
            "busy_cpu_pct": _num(raw.get("busy_cpu_pct"), DEFAULT_BUSY_CPU_PCT),
            "ram_floor_gb": _num(raw.get("ram_floor_gb"), DEFAULT_RAM_FLOOR_GB),
            "floor_s": floor, "ceiling_s": ceiling,
            "work_hours": DEFAULT_WORK_HOURS if hours is None else str(hours),
            "work_days": tuple(clean)}


def config_for(settings, static) -> dict:
    return config(section(settings), static)


def _scales(level: str, boost: bool = True) -> dict[str, float]:
    """Per-cost-class share scale; `boost` False keeps pressure at 1x."""
    if level == "busy":
        return {"cheap": 0.5, "walk": 0.0, "heavy": 0.0}
    if level == "pressure":
        return {"cheap": 1.0, "walk": 2.0, "heavy": 2.0} if boost else             {"cheap": 1.0, "walk": 1.0, "heavy": 1.0}
    if level == "quiet":
        return {"cheap": 1.0, "walk": 2.0, "heavy": 1.0}
    return {"cheap": 1.0, "walk": 1.0, "heavy": 1.0}


def _parse_hour(text):
    try:
        hour, minute = str(text).strip().split(":", 1)
        return time(int(hour), int(minute))
    except (TypeError, ValueError):
        return None


def _inside_work_window(now, cfg):
    """True/False inside the configured local window, None when unknown or off."""
    hours = str(cfg.get("work_hours", DEFAULT_WORK_HOURS) or "").strip()
    if not hours or not isinstance(now, datetime):
        return None
    local = now.astimezone() if now.tzinfo is not None else now
    try:
        start_s, end_s = hours.split("-", 1)
        start, end = _parse_hour(start_s), _parse_hour(end_s)
    except ValueError:
        return None
    if start is None or end is None or start == end:
        return None
    days = cfg.get("work_days", DEFAULT_WORK_DAYS)
    if local.isoweekday() not in set(days):
        return False
    cur = local.time().replace(tzinfo=None)
    return start <= cur < end if start < end else cur >= start or cur < end


def _volume_rows(value):
    return list(value) if isinstance(value, (list, tuple)) else None


def _free(row):
    return _num(row.get("free_gb")) if isinstance(row, dict) else None


def _foreground(value):
    if not isinstance(value, (list, tuple, set, frozenset)):
        return None
    return {str(v).lower() for v in value}


def _fmt_gb(value):
    return f"{value:g}GB"


def decide(inputs, cfg) -> Pace:
    """The pure pace decision: missing inputs remove only the rules needing
    them; with no environmental input the answer is static normal/unknown."""
    inputs = inputs if isinstance(inputs, dict) else {}
    cfg = dict(cfg) if isinstance(cfg, dict) else {}
    for key in ("work_hours", "work_days"):
        if key in inputs:
            cfg[key] = inputs[key]
    static_budget = _num(cfg.get("pass_budget_s"), DEFAULT_PASS_BUDGET_S)
    ceiling = min(_num(cfg.get("ceiling_s"), DEFAULT_CEILING_S), MAX_CEILING_S)
    floor = min(_num(cfg.get("floor_s"), DEFAULT_FLOOR_S), ceiling)
    static_max = int(_num(cfg.get("max_per_pass"), DEFAULT_MAX_PER_PASS))
    quiet_cpu = _num(cfg.get("quiet_cpu_pct"), DEFAULT_QUIET_CPU_PCT)
    busy_cpu = _num(cfg.get("busy_cpu_pct"), DEFAULT_BUSY_CPU_PCT)
    ram_floor = _num(cfg.get("ram_floor_gb"), DEFAULT_RAM_FLOOR_GB)
    volumes = _volume_rows(inputs.get("volumes"))
    ram, cpu = _num(inputs.get("ram_free_gb")), _num(inputs.get("cpu_pct"))
    power = inputs.get("power_mode")
    power = str(power).lower() if power is not None else None
    battery = inputs.get("on_battery")
    battery = bool(battery) if battery is not None else None
    foreground = _foreground(inputs.get("foreground"))
    inside = _inside_work_window(inputs.get("now"), cfg)
    window_off = not str(cfg.get("work_hours", DEFAULT_WORK_HOURS) or "").strip()
    volume_known = bool(volumes) and any(
        _free(row) is not None or str(row.get("tier") or "") in ("housekeeping", "aggressive", "critical")
        for row in volumes if isinstance(row, dict))
    readable = [volume_known, ram is not None, cpu is not None, bool(power),
                battery is not None, foreground is not None]
    confidence = "measured" if all(readable) else "partial" if any(readable) else "unknown"

    def clamp_budget(value, may_exceed_static):
        """Only quiet/pressure may exceed the static budget; every other level
        is min(static, clamp). A static 0 (no cap) is never turned into a cap."""
        if static_budget <= 0:
            return static_budget
        bounded = min(ceiling, max(floor, float(value)))
        return bounded if may_exceed_static else min(static_budget, bounded)

    def finish(level, budget, max_per_pass, heavy_allowed, reasons, boost=False):
        return Pace(level, clamp_budget(budget, boost), _scales(level, boost),
                    max(1, int(max_per_pass)), bool(heavy_allowed), list(reasons),
                    confidence, floor, ceiling, static_budget, list(volumes or []))

    if not any(readable):
        # Unknown: exactly the static values, never clamped or scaled.
        return Pace("normal", static_budget, _scales("normal"), max(1, static_max),
                    True, [], confidence, floor, ceiling, static_budget, list(volumes or []))

    busy_reasons = []
    if cpu is not None and cpu >= busy_cpu:
        busy_reasons.append(f"cpu {cpu:g}%")
    if ram is not None and ram < ram_floor:
        busy_reasons.append(f"ram {_fmt_gb(ram)} < {_fmt_gb(ram_floor)} floor")
    if power in ("paused", "low", "gaming"):
        busy_reasons.append(f"power {power}")
    if foreground is not None and "game" in foreground:
        busy_reasons.append("game session")
    if (inside is True and foreground is not None and "ide" in foreground
            and cpu is not None and cpu > quiet_cpu):
        if not any(r.startswith("cpu ") for r in busy_reasons):
            busy_reasons.insert(0, f"cpu {cpu:g}%")
        busy_reasons += ["work window", "ide session"]

    pressure_rows = [row for row in volumes or [] if isinstance(row, dict)
                     and str(row.get("tier") or "") in ("aggressive", "critical")]
    if pressure_rows:
        reasons = [f"{row.get('drive') or '?'} {row.get('tier')}" for row in pressure_rows]
        critical = any(str(row.get("tier")) == "critical" for row in pressure_rows)
        # Pressure keeps its order and heavy access, but the budget only doubles
        # when at least one load reading is known and no busy signal contradicts
        # it (a critical volume overrides busy signals: a full disk kills runs).
        loosen = (ram is not None or cpu is not None) and (critical or not busy_reasons)
        heavy = not (ram is not None and ram < ram_floor)
        return finish("pressure", static_budget * 2.0, static_max, heavy,
                      reasons + busy_reasons, boost=loosen)

    if busy_reasons:
        return finish("busy", static_budget * 0.5, static_max, False, busy_reasons)

    volumes_ok = bool(volumes) and all(isinstance(row, dict) and _free(row) is not None
                                       and str(row.get("tier") or "") == "ok"
                                       for row in volumes)
    quiet_time = window_off or inside is False
    if (quiet_time and cpu is not None and cpu < quiet_cpu and foreground is not None
            and not (foreground & {"game", "ide"}) and battery is False and volumes_ok):
        reasons = (["outside work window"] if inside is False else [])
        reasons += [f"cpu {cpu:g}%", "volumes ok"]
        return finish("quiet", static_budget * 2.0, static_max * 3, True, reasons,
                      boost=True)
    return finish("normal", static_budget, static_max, True, [])
