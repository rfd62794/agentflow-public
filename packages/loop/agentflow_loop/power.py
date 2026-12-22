"""Power modes: one switch that dims or restores an install without editing its config.

The mode is state, not config - `state_dir / "power.json"`, written by
`agentflow power <mode>` or the chat verb `power`, never by editing agentflow.toml:

    {"mode": "low", "since": "<iso>", "until": "<iso or absent>",
     "set_by": "cli", "set_by_actor": "robert-claude-tower", "reason": "meeting"}

`set_by` is the door the write came through (cli / mcp / remote / a chat actor);
`set_by_actor` names WHO acted when the door knows it. An adaptive record also
carries `effective` (its band) and, once the liveness step has slid it,
`slid_by`/`slid_at`/`slide_reason` - a slide never rewrites the setter fields.

`until` is optional and expiry is a read-time check - nothing needs a timer.
A missing or unreadable file is `normal`, never an error and never a different
mode, so a fresh install and a restored one look identical.

Each mode maps to an Overlay, and the overlay only ever tightens: `low` cuts the
pulse to liveness and zeroes the dispatch ceilings, `paused` stops the levels
entirely and narrows chat to status/power/help, `full` allows every level the
pulse vocabulary knows (an install whose config already enables them all sees
no difference from `normal`), and `normal` is no overlay at all. `max` is the
odd one out: a timed boost that RAISES limits instead of tightening them, so it
is the only mode that requires --for and the only one bounded by the hard
floors below rather than by the config alone.

The built-in table is extensible by config: a `[power.profiles.<name>]` table
in agentflow.toml defines an additional named profile out of the same eight
Overlay fields, resolvable everywhere a built-in is (known_modes merges them;
built-ins win a name collision, and config.load() warns on one). A profile is
still state-only - it writes the same power.json, never the toml.
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop.config import PULSE_LEVELS

MODES = ("full", "normal", "low", "paused", "gaming", "max", "overseer", "adaptive")
STATE_FILE = "power.json"
# The chat kinds still routed while paused; every other verb gets the paused line.
PAUSED_ALLOW = frozenset({"status", "power", "help"})

# No mode, config key or override may cross these. max raises limits only up to them.
HARD_MAX_AGENTS = 32           # sanity bound only (a runaway config), NOT the working ceiling
HARD_MIN_FREE_RAM_GB = 1.5     # free-RAM floor never goes below this
HARD_MAX_CPU_PCT = 95.0        # sustained-CPU ceiling never goes above this (and is never unset under max)
MAX_FOR_HOURS_DEFAULT = 8.0    # longest boost unless [power] max_for_hours says otherwise (itself capped at 24)
MAX_FOR_HOURS_CAP = 24.0       # even a configured max_for_hours never goes past a day
# The overseer beat (`beat_minutes` below): overseer sessions pace their
# self-refilling loop on it - 3m under max, 5m otherwise, never under 2.
BEAT_MINUTES_DEFAULT = 5.0
MAX_BEAT_MINUTES_DEFAULT = 3.0
BEAT_MINUTES_FLOOR = 2.0
MAX_CPU_PCT_DEFAULT = 90.0     # the CPU ceiling an unset [limits] max_cpu_pct gets under max

# Adaptive mode's starting point is the safe middle band. Tightening (toward
# low) needs adaptive_enter_s of continuous pressure; loosening (toward full)
# needs adaptive_exit_s of continuous clear readings. The RAM/CPU band keys are
# [power] overrides over these defaults; the configured [limits] floor/ceiling
# are the machine-specific defaults where they exist.
ADAPTIVE_ENTER_S_DEFAULT = 120.0
ADAPTIVE_EXIT_S_DEFAULT = 300.0
ADAPTIVE_ROOM_FREE_RAM_GB_DEFAULT = 8.0
ADAPTIVE_FLOOR_FREE_RAM_GB_DEFAULT = 4.0
ADAPTIVE_PRESSURE_CPU_PCT_DEFAULT = 80.0
ADAPTIVE_ROOM_CPU_PCT_DEFAULT = 50.0
ADAPTIVE_MAX_GAP_S_DEFAULT = 600.0
# The effective max gap is never under this many liveness intervals, so a slow
# liveness cadence can't reset the hold clock on every tick (_adaptive_max_gap).
ADAPTIVE_GAP_LIVENESS_MULTIPLE = 2.5
ADAPTIVE_EFFECTIVE_MODES = ("full", "normal", "low")
# A slide's provenance token, recorded as `slid_by` beside the human's own
# set_by/set_by_actor/reason (which a slide never touches).
SLID_BY = "auto-adaptive"


@dataclass(frozen=True)
class Overlay:
    """What a mode changes about the install's configured behaviour; None = leave it."""
    levels: tuple[str, ...] | None = None        # intersected with [pulse] levels
    max_runs_per_day: int | None = None          # a devin ceiling; only ever tightens
    claude_reserve: float | None = None          # replaces the configured reserve
    chat_allow: frozenset[str] | None = None     # chat kinds still routed; None = all
    # The gaming/overseer modes' [limits] tightenings (gaming_limits below) -
    # deliberately not a pinned concurrency number: the existing slot arithmetic
    # decides. The field names stay gaming_*; overseer reuses them (the [power]
    # config key prefix is what differs per mode, see overlay() below).
    gaming_max_concurrent_agents: int | None = None   # min()'d with limits.max_concurrent_agents
    gaming_min_free_ram_gb: float | None = None       # max()'d with limits.min_free_ram_gb
    gaming_max_cpu_pct: float | None = None           # min()'d with limits.max_cpu_pct (unset -> on)
    gaming_agent_cpu_pct: float | None = None         # max()'d with limits.agent_cpu_pct


_OVERLAYS = {
    "normal": Overlay(),
    # "all configured levels": under due()'s intersect the configured set stands -
    # the mode's value is the recorded name a peer install can see.
    "full": Overlay(levels=PULSE_LEVELS),
    # Deliberate zero, same intent as `overseer`: a low-power install is
    # conserving, so local Devin runs - and the pytest trees they spawn - go
    # nowhere here; host-scoped assignees carry them on the peer install
    # (Power_Mode_Run_Ceiling: the decision is recorded, not inherited).
    "low": Overlay(levels=("liveness",), max_runs_per_day=0, claude_reserve=0.0),
    "paused": Overlay(levels=(), max_runs_per_day=0, claude_reserve=0.0,
                      chat_allow=PAUSED_ALLOW),
    # Everything but `full` still runs (liveness keeps the auto-detect alive), chat
    # stays fully routed (chat_allow None), and the four gaming_* fields tighten the
    # same [limits] inputs effective_limit()/resources_ok() already read.
    "gaming": Overlay(levels=tuple(l for l in PULSE_LEVELS if l != "full"),
                      gaming_max_concurrent_agents=2, gaming_min_free_ram_gb=4.0,
                      gaming_max_cpu_pct=60, gaming_agent_cpu_pct=25),
    # The boost: every pulse level and no budget touches (max_runs_per_day,
    # claude_reserve and chat_allow stay None - max never loosens a budget).
    # The raised [limits] it produces live in mode_limits(), not this overlay.
    "max": Overlay(levels=PULSE_LEVELS),
    # Claude-only: every level but `full` keeps running, chat stays fully routed
    # (chat_allow None), Devin gets zero local runs (max_runs_per_day=0 - spend.cfg()
    # already reads power.overlay(settings).max_runs_per_day generically and tightens
    # the daily ceiling to it, so Devin work has nowhere to go on THIS install; it
    # goes to the peer install via the existing devin-tower host-scoped assignee -
    # queue_block.py's ASSIGNEES/HOST_SCOPED, untouched by this directive), and the
    # same four [limits] tightenings gaming uses pace Claude subagents through
    # admission.effective_limit()/resources.resources_ok() (agent_gate.py).
    "overseer": Overlay(levels=tuple(l for l in PULSE_LEVELS if l != "full"),
                        max_runs_per_day=0,
                        gaming_max_concurrent_agents=2, gaming_min_free_ram_gb=4.0,
                        gaming_max_cpu_pct=60, gaming_agent_cpu_pct=25),
}

# Adaptive never rewrites its recorded mode name. Its record carries one of
# these effective bands instead: full and normal are exactly the built-in
# shapes, while low is the built-in low dim plus gaming-style capacity
# tightenings. The liveness adaptive_step only ever moves this field after a
# hold; pulse scheduling, budgets and admission then read it through overlay().
_ADAPTIVE_OVERLAYS = {
    "full": _OVERLAYS["full"],
    "normal": _OVERLAYS["normal"],
    "low": Overlay(levels=("liveness",), max_runs_per_day=0, claude_reserve=0.0,
                   gaming_max_concurrent_agents=1, gaming_min_free_ram_gb=4.0,
                   gaming_max_cpu_pct=50, gaming_agent_cpu_pct=20),
}

# The modes whose overlays are per-install tunable, each through its own [power]
# key prefix: <prefix>_<suffix> overrides the Overlay's gaming_<suffix> field.
_TUNABLE_PREFIXES = {"gaming": "gaming", "overseer": "overseer"}
_TUNABLE_SUFFIXES = ("max_concurrent_agents", "min_free_ram_gb", "max_cpu_pct",
                     "agent_cpu_pct")


def _profiles(settings) -> dict:
    """The install's [power.profiles.<name>] tables: name -> raw spec dict. Only
    table values count - a scalar or malformed entry is ignored, the same
    fail-soft posture as the [power] gaming_* keys."""
    cfg = getattr(settings, "power", None) or {}
    profiles = cfg.get("profiles")
    if not isinstance(profiles, dict):
        return {}
    return {str(name): spec for name, spec in profiles.items()
            if isinstance(spec, dict)}


def _profile_overlay(spec: dict) -> Overlay:
    """One [power.profiles.<name>] table as an Overlay - the same eight fields a
    built-in's carries. Only keys present AND parseable set a field; unknown
    keys are ignored ([power] is a permissive section - its schema is the
    install's own)."""
    fields: dict = {}
    raw = spec.get("levels")
    if isinstance(raw, (list, tuple)):
        fields["levels"] = tuple(str(x) for x in raw)
    raw = spec.get("chat_allow")
    if isinstance(raw, (list, tuple)):
        fields["chat_allow"] = frozenset(str(x) for x in raw)
    for key in ("max_runs_per_day", "gaming_max_concurrent_agents"):
        try:
            fields[key] = int(spec[key])
        except (KeyError, TypeError, ValueError):
            pass
    for key in ("claude_reserve", "gaming_min_free_ram_gb", "gaming_max_cpu_pct",
                "gaming_agent_cpu_pct"):
        try:
            fields[key] = float(spec[key])
        except (KeyError, TypeError, ValueError):
            pass
    return Overlay(**fields)


def known_modes(settings) -> tuple[str, ...]:
    """Every mode name this install accepts: the built-ins (MODES) plus its
    [power.profiles.<name>] entries. Built-ins win a name collision - a config
    profile named e.g. `paused` is dead config (config.load() warns on it),
    never a silent redefinition of a built-in's meaning."""
    return MODES + tuple(name for name in _profiles(settings) if name not in MODES)


_DURATION_RE = re.compile(r"^(?:(\d+(?:\.\d+)?)h)?\s*(?:(\d+(?:\.\d+)?)m)?$")


def _path(settings) -> Path:
    return Path(settings.state_dir) / STATE_FILE


def _parse_dt(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _expired(until: datetime, now: datetime) -> bool:
    try:
        return now >= until
    except TypeError:                  # one side aware, one naive: compare naive local
        return now.replace(tzinfo=None) >= until.replace(tzinfo=None)


def read_raw(settings, now: datetime | None = None) -> dict | None:
    """The stored record after read-time expiry, whatever its mode - including a
    mode this binary does not know (a newer version's record). read() filters
    those to None; this exists so a caller deciding "did a human set a mode" can
    see them (auto-gaming must never clobber one)."""
    try:
        data = json.loads(_path(settings).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    until = _parse_dt(data.get("until"))
    if until is not None and _expired(until, now or datetime.now().astimezone()):
        return None
    return data


def read(settings, now: datetime | None = None) -> dict | None:
    """The stored mode record after read-time expiry; None means `normal`. A
    stored mode this install no longer knows - a newer version's record, or a
    config profile since removed from [power.profiles] - filters to None."""
    data = read_raw(settings, now)
    if data is None or data.get("mode") not in known_modes(settings):
        return None
    return data


def current(settings, now: datetime | None = None) -> str:
    """The install's mode right now: the stored mode, or `normal` when none applies."""
    rec = read(settings, now)
    return str(rec["mode"]) if rec else "normal"


def _adaptive_effective(rec: dict | None) -> str:
    """The effective band one adaptive record carries; anything absent or stale
    fails soft to normal, the safe middle band."""
    effective = str((rec or {}).get("effective") or "normal")
    return effective if effective in ADAPTIVE_EFFECTIVE_MODES else "normal"


def effective_mode(settings, now: datetime | None = None) -> str:
    """The mode whose overlay is actually in force. For every recorded mode but
    adaptive this is current(); adaptive resolves to its recorded effective band."""
    rec = read(settings, now)
    mode = str(rec["mode"]) if rec else "normal"
    return _adaptive_effective(rec) if mode == "adaptive" else mode


def mode_label(settings, now: datetime | None = None) -> str:
    """The mode as a reader should see it: current() for every recorded mode but
    adaptive, which reads `adaptive(<band>)` so a display names both the human's
    choice and the band in force. Use effective_mode() for "are we in low"
    decisions; this is for labels only."""
    rec = read(settings, now)
    mode = str(rec["mode"]) if rec else "normal"
    return f"adaptive({_adaptive_effective(rec)})" if mode == "adaptive" else mode


def overlay(settings, now: datetime | None = None) -> Overlay:
    """The current mode's overlay; `normal` (and any gap) is all-None.

    The lookup merges _OVERLAYS with this install's [power.profiles.<name>]
    tables - built-ins first, so a config name colliding with a built-in is
    ignored (config.load() warns on it). Two built-in modes are additionally
    per-install tunable, each through its own [power] key prefix over the same
    four Overlay fields: `gaming` via [power] gaming_*, `overseer` via [power]
    overseer_* (a missing or unparsable key keeps the _OVERLAYS default for
    that field). Adaptive resolves through its record's effective band; only
    the low band is tunable, via [power] adaptive_* over the same four fields.
    Every other mode returns its recorded overlay untouched."""
    rec = read(settings, now)
    mode = str(rec["mode"]) if rec else "normal"
    adaptive_effective = _adaptive_effective(rec) if mode == "adaptive" else None
    if mode == "adaptive":
        ov = _ADAPTIVE_OVERLAYS.get(adaptive_effective, Overlay())
    else:
        ov = _OVERLAYS.get(mode)
        if ov is None:
            spec = _profiles(settings).get(mode)
            ov = _profile_overlay(spec) if spec is not None else Overlay()
    prefix = _TUNABLE_PREFIXES.get(mode)
    if mode == "adaptive":
        prefix = "adaptive" if adaptive_effective == "low" else None
    if prefix is None:
        return ov
    cfg = getattr(settings, "power", None) or {}
    overrides = {}
    for suffix in _TUNABLE_SUFFIXES:
        cfg_key = f"{prefix}_{suffix}"
        if cfg_key not in cfg:
            continue
        field = f"gaming_{suffix}"          # the Overlay's field names stay gaming_*
        try:
            overrides[field] = int(cfg[cfg_key]) if suffix == "max_concurrent_agents" \
                else float(cfg[cfg_key])
        except (TypeError, ValueError):
            continue                         # unparsable: keep the _OVERLAYS default
    return replace(ov, **overrides) if overrides else ov


def _power_float(cfg: dict, key: str) -> float | None:
    """One [power] key as a float; None when missing or unparsable - the same
    fail-soft rule overlay() applies to the gaming_* keys."""
    try:
        return float(cfg[key])
    except (KeyError, TypeError, ValueError):
        return None


def _max_agents_ceiling(cfg: dict) -> int:
    """The agent-count bound mode_limits returns under `max`: [power]
    max_concurrent_agents pins it lower when a human set one (clamped into
    1..HARD_MAX_AGENTS), otherwise HARD_MAX_AGENTS - a runaway guard, not a
    target. The RAM/CPU slot probes in effective_limit() decide the working
    number on every tick."""
    pin = _power_float(cfg, "max_concurrent_agents")
    if pin is None:
        return HARD_MAX_AGENTS
    return min(max(int(pin), 1), HARD_MAX_AGENTS)


def _max_limits(settings, limits):
    """Under `max` the configured counts stop being ceilings - the install runs
    at whatever its measured headroom supports, bounded by the hard floors:
      max_concurrent_agents -> _max_agents_ceiling (the pin, or HARD_MAX_AGENTS);
                                 a configured 0 stays 0 - max never opens it
      min_free_ram_gb       -> [power] max_min_free_ram_gb or the configured
                                 floor, never below HARD_MIN_FREE_RAM_GB
      max_cpu_pct           -> [power] max_max_cpu_pct or MAX_CPU_PCT_DEFAULT,
                                 never above HARD_MAX_CPU_PCT and never unset
                                 (the boost always carries a CPU guard)
    Every other field (agent_ram_gb, agent_cpu_pct, solo_hours, ...) passes
    through untouched. Returns a copy - the configured limits object is never
    mutated."""
    cfg = getattr(settings, "power", None) or {}
    overrides = {}
    configured_agents = int(getattr(limits, "max_concurrent_agents", 0) or 0)
    if configured_agents > 0:
        overrides["max_concurrent_agents"] = _max_agents_ceiling(cfg)
    ram = _power_float(cfg, "max_min_free_ram_gb")
    overrides["min_free_ram_gb"] = max(
        HARD_MIN_FREE_RAM_GB,
        ram if ram is not None else float(getattr(limits, "min_free_ram_gb", 4.0) or 4.0))
    cpu = _power_float(cfg, "max_max_cpu_pct")
    overrides["max_cpu_pct"] = min(HARD_MAX_CPU_PCT,
                                   cpu if cpu is not None and cpu > 0 else MAX_CPU_PCT_DEFAULT)
    return SimpleNamespace(**{**vars(limits), **overrides})


def mode_limits(settings, now: datetime | None = None):
    """`settings.limits` adjusted for the current mode - the single seam through
    which a mode changes limits (admission.effective_limit and
    resources.resources_ok/enough_ram read it).

    `max` raises: _max_limits() lifts the ceilings up to the hard floors and the
    slot probes decide the working count. `gaming` and `overseer` tighten: a
    shallow copy with up to four fields tightened by the current overlay:
      max_concurrent_agents  -> min(configured, overlay value)   IF configured > 0
                                 (0 is an explicit "no local dispatch"; gaming never opens that)
      min_free_ram_gb        -> max(configured or 4.0, overlay value)
      max_cpu_pct            -> min(configured, overlay value) IF configured > 0,
                                 ELSE the overlay value itself  (0/unset = "no ceiling" today;
                                 gaming turning that into a 60% ceiling IS a tightening, not a
                                 loosening, so unset is treated as infinite here, not as zero)
      agent_cpu_pct          -> max(configured or 25, overlay value)
    Every other Limits field (agent_ram_gb, solo_hours, budget_reserve_minutes,
    cpu_sample_seconds, skip_on_battery, ...) passes through untouched. Safe to
    substitute for `settings.limits` anywhere it is read today - `overlay()` for
    every mode but gaming/overseer carries none of these four fields, so this
    returns `settings.limits` itself, unchanged, in that case.
    """
    limits = getattr(settings, "limits", None)
    if limits is None:
        return limits
    try:
        if current(settings, now) == "max":
            return _max_limits(settings, limits)
        ov = overlay(settings, now)
    except Exception:
        return limits                  # an unreadable mode store never adjusts
    overrides = {}
    ceiling = int(getattr(limits, "max_concurrent_agents", 0) or 0)
    if ov.gaming_max_concurrent_agents is not None and ceiling > 0:
        overrides["max_concurrent_agents"] = min(ceiling, ov.gaming_max_concurrent_agents)
    ram_floor = float(getattr(limits, "min_free_ram_gb", 4.0) or 4.0)
    if ov.gaming_min_free_ram_gb is not None:
        overrides["min_free_ram_gb"] = max(ram_floor, ov.gaming_min_free_ram_gb)
    cpu_ceiling = float(getattr(limits, "max_cpu_pct", 0) or 0)
    if ov.gaming_max_cpu_pct is not None:
        overrides["max_cpu_pct"] = (min(cpu_ceiling, ov.gaming_max_cpu_pct) if cpu_ceiling > 0
                                    else ov.gaming_max_cpu_pct)
    agent_cpu = float(getattr(limits, "agent_cpu_pct", 25) or 25)
    if ov.gaming_agent_cpu_pct is not None:
        overrides["agent_cpu_pct"] = max(agent_cpu, ov.gaming_agent_cpu_pct)
    result = SimpleNamespace(**{**vars(limits), **overrides}) if overrides else limits
    try:
        from agentflow_loop import headroom_admission
        return headroom_admission.apply(settings, now, result)
    except Exception:                                                    # noqa: BLE001
        return result                  # headroom evidence never breaks the gate


def gaming_limits(settings, now: datetime | None = None):
    """The pre-`max` name for mode_limits(); kept so callers written before the
    generalization still resolve the same seam."""
    return mode_limits(settings, now)


def beat_minutes(settings, now: datetime | None = None) -> float:
    """The overseer beat cadence the current mode asks for, in minutes:
    [power] max_beat_minutes under `max` (default 3), [power] beat_minutes
    otherwise (default 5), floored at BEAT_MINUTES_FLOOR. Overseer sessions
    (the Claude /loop and Devin /overseer-loop) read this to pace their loops -
    under max the install expects progress to chug at 3 minutes, on leaving it
    the same call says 5 again."""
    try:
        under_max = effective_mode(settings, now) == "max"
    except Exception:
        under_max = False
    cfg = getattr(settings, "power", None) or {}
    key, default = ("max_beat_minutes", MAX_BEAT_MINUTES_DEFAULT) if under_max \
        else ("beat_minutes", BEAT_MINUTES_DEFAULT)
    raw = _power_float(cfg, key)
    return max(BEAT_MINUTES_FLOOR, raw if raw is not None else default)


def limits_line(settings, now: datetime | None = None, live_agents: int | None = None) -> str:
    """`agents 7 · ram floor 1.5 GB · cpu ceiling 90%` - the effective limits the
    current mode produces, for the `agentflow power` readout. `live_agents` is
    the caller's measured headroom count (admission.effective_limit under max);
    without it the agents figure is the mode's ceiling."""
    lim = mode_limits(settings, now)
    agents = int(getattr(lim, "max_concurrent_agents", 0) or 0)
    if live_agents is not None:
        agents = live_agents
    ram = float(getattr(lim, "min_free_ram_gb", 0) or 0)
    cpu = float(getattr(lim, "max_cpu_pct", 0) or 0)
    return (f"agents {agents} · ram floor {ram:g} GB · cpu ceiling "
            + (f"{cpu:g}%" if cpu > 0 else "none"))


def priority_flags(settings, now: datetime | None = None) -> int:
    """0, or (Windows only) subprocess.BELOW_NORMAL_PRIORITY_CLASS while the
    effective mode is gaming. Callers OR this into their own `creationflags`.
    Never raises: an unreadable settings object or a non-Windows platform is 0,
    the same fail-soft posture as the rest of this module."""
    try:
        gaming = os.name == "nt" and current(settings, now) == "gaming"
    except Exception:
        return 0
    return subprocess.BELOW_NORMAL_PRIORITY_CLASS if gaming else 0


def _default_minutes(settings) -> float:
    """[power] default_for_minutes: a mode set without --for expires after this; 0 = never."""
    try:
        return float((getattr(settings, "power", None) or {}).get("default_for_minutes") or 0)
    except (TypeError, ValueError):
        return 0


def _max_for_hours(settings) -> float:
    """The longest `power max --for` accepts, in hours: [power] max_for_hours
    (default MAX_FOR_HOURS_DEFAULT), itself capped at MAX_FOR_HOURS_CAP. An
    unparsable or non-positive key falls back to the default - the same
    fail-soft posture as the other [power] keys."""
    raw = _power_float(getattr(settings, "power", None) or {}, "max_for_hours")
    if raw is None or raw <= 0:
        raw = MAX_FOR_HOURS_DEFAULT
    return min(raw, MAX_FOR_HOURS_CAP)


def _write_record(path: Path, rec: dict) -> None:
    """Write one power record atomically. adaptive_step shares this seam so a
    slide is exactly as atomic as a human's mode write."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / (path.name + ".tmp")
    tmp.write_text(json.dumps(rec, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def set_mode(settings, mode: str, *, for_: timedelta | None = None,
             set_by: str = "", set_by_actor: str = "", reason: str = "",
             now: datetime | None = None) -> dict | None:
    """Write the mode atomically (power.json.tmp + os.replace); `normal` deletes the
    file so a restored install looks exactly like a fresh one. Returns the stored
    record, or None for `normal`.

    `max` is the one mode that always carries --for: a boost never runs
    open-ended, so a missing --for refuses (it does NOT fall back to
    default_for_minutes) and one past the install's max_for_hours cap refuses
    naming the cap."""
    if mode not in known_modes(settings):
        raise ValueError(f"unknown power mode {mode!r}; use one of "
                         f"{', '.join(known_modes(settings))}")
    now = now or datetime.now().astimezone()
    path = _path(settings)
    if mode == "normal":
        try:
            path.unlink()
        except OSError:
            pass
        return None
    if mode == "max":
        if for_ is None:
            raise ValueError(
                "max needs --for (e.g. --for 2h); a boost never runs open-ended")
        cap = _max_for_hours(settings)
        if for_ > timedelta(hours=cap):
            raise ValueError(
                f"max is capped at {cap:g}h per boost ([power] max_for_hours, "
                f"itself capped at {MAX_FOR_HOURS_CAP:g}h); ask for a shorter --for")
    elif for_ is None:
        minutes = _default_minutes(settings)
        for_ = timedelta(minutes=minutes) if minutes > 0 else None
    rec = {"mode": mode, "since": now.isoformat(), "set_by": set_by}
    if mode == "adaptive":
        # The safe middle band stands until the liveness step has measured a
        # held reason to tighten or loosen. effective_since is the band's clock;
        # since stays the mode's own clock across later slides.
        rec["effective"] = "normal"
        rec["effective_since"] = rec["since"]
    if set_by_actor:
        rec["set_by_actor"] = set_by_actor
    if for_ is not None:
        rec["until"] = (now + for_).isoformat()
    if reason:
        rec["reason"] = reason
    _write_record(path, rec)
    return rec


# --- who may set it (Power_Authority_Parity_Directive) -----------------------------
#
# The MCP `power` tool and `agentflow power` are two doors to this file; both now
# apply may_set(): Robert's human-shaped actors, names in `[power] setters`, and
# the "overseer" shorthand alone may write. A non-human setter must quote
# Robert's command in `reason`.


def may_set(settings, actor: str) -> tuple[bool, str]:
    """May `actor` set this install's power mode? (allowed, refusal) - the refusal
    text is what both doors print, "" on allow. Fails closed, never wider."""
    actor = str(actor or "")
    try:
        if _is_human(settings, actor):
            return True, ""
        setters = _setters(settings)
        if actor in setters or ("overseer" in setters and _is_overseer(settings, actor)):
            return True, ""
    except Exception:                                                    # noqa: BLE001
        pass                          # a broken config refuses, never widens
    return False, f"setting the power mode is Robert's; actor {actor!r} may only read it"


def delegated_setter(settings, actor: str) -> bool:
    """True when `actor` may set ONLY via [power] setters (a name or the "overseer"
    shorthand) - the case that must carry a reason quoting Robert's command."""
    try:
        setters = _setters(settings)
        return (not _is_human(settings, actor)
                and (actor in setters
                     or ("overseer" in setters and _is_overseer(settings, actor))))
    except Exception:                                                    # noqa: BLE001
        return False


def _setters(settings) -> set:
    """This install's `[power] setters`; default empty - editing the toml IS approval."""
    return {str(a) for a in ((getattr(settings, "power", None) or {}).get("setters") or [])}


def _is_human(settings, actor: str) -> bool:
    """[approvers] humans plus the queue's HUMAN_ACTORS (robert-claude and its
    install-scoped forms, tobor-chat, robert-slack)."""
    from directive_queue_mcp import queue_block as qb
    return actor in set(getattr(settings, "approvers", ()) or ()) | set(qb.HUMAN_ACTORS)


def _is_overseer(settings, actor: str) -> bool:
    """An overseer of ANY kind (claude/devin/agy, install-scoped or not) or one
    named in this install's identity file - equal rights, equal reason rule."""
    from directive_queue_mcp import queue_block as qb
    return actor in qb.OVERSEER_ACTORS or actor in _own_overseers(settings)


def _own_overseers(settings) -> set:
    """This install's own overseer delegates: overseer-shaped names (an `overseer`
    token in the hyphen-split name) in docs/identity/<install>.actors."""
    install = str(getattr(settings, "name", "") or "")
    if not install:
        return set()
    from agentflow_loop import config as loop_config
    from directive_queue_mcp import identity
    return {n for n in identity.actors(loop_config.REPO_ROOT, install)
            if "overseer" in n.split("-")}


def set_checked(settings, mode: str, for_: str | timedelta | None = None, *,
                actor: str = "", set_by: str = "", reason: str = "",
                now: datetime | None = None) -> dict:
    """The authority-gated write both doors share: may_set(), the delegated
    setter's reason rule, then set_mode's own mode/duration rules. Returns
    {"mode", "status"} or {"error": ...} - never raises."""
    ok, why = may_set(settings, actor)
    if not ok:
        return {"error": why}
    if delegated_setter(settings, actor) and not (reason or "").strip():
        return {"error": f"actor {actor!r} sets power only via [power] setters, which needs "
                         "a non-empty reason quoting Robert's command "
                         "(e.g. reason='Robert 15:02: max for 4h')"}
    if mode not in known_modes(settings):
        return {"error": f"unknown power mode {mode!r}; use one of "
                         f"{', '.join(known_modes(settings))}"}
    now = now or datetime.now().astimezone()
    delta = None
    if for_:
        delta = for_ if isinstance(for_, timedelta) else parse_duration(str(for_))
        if delta is None:
            return {"error": f"bad duration {for_!r}: want e.g. 30m, 2h or 1h30m"}
    try:
        set_mode(settings, mode, for_=delta, set_by=set_by,
                 set_by_actor=actor, reason=reason, now=now)
    except ValueError as exc:               # `max` refuses a missing or over-cap for_
        return {"error": str(exc)}
    return {"mode": current(settings, now), "status": status_line(settings, now)}


def parse_duration(text: str) -> timedelta | None:
    """`30m`, `2h`, `1h30m` -> a timedelta; anything else (and zero) -> None."""
    m = _DURATION_RE.match((text or "").strip())
    if not m or not (m.group(1) or m.group(2)):
        return None
    delta = timedelta(hours=float(m.group(1) or 0), minutes=float(m.group(2) or 0))
    return delta if delta > timedelta(0) else None


def clock(iso: str | None) -> str:
    """"14:30" today, "Wed 23 Sep 14:30" another day; "" when there is nothing to read."""
    if not iso:
        return ""
    try:
        when = datetime.fromisoformat(str(iso))
    except ValueError:
        return str(iso)
    today = datetime.now().astimezone().date()
    return when.strftime("%H:%M") if when.date() == today else when.strftime("%a %d %b %H:%M")


def status_line(settings, now: datetime | None = None) -> str:
    """`mode=low since=14:30 until=16:00 set_by=cli beat=5m` - the `agentflow power`
    readout. The beat figure is the overseer cadence beat_minutes() reports
    (3m under max, 5m otherwise); `max` renders upper-case so the boost reads
    `mode=MAX` wherever this line lands."""
    rec = read(settings, now)
    beat = f"beat={beat_minutes(settings, now):g}m"
    if rec is None:
        return f"mode=normal {beat}"
    if rec["mode"] == "adaptive":
        mode = f"adaptive({_adaptive_effective(rec)})"
    else:
        mode = rec["mode"].upper() if rec["mode"] == "max" else rec["mode"]
    parts = [f"mode={mode}"]
    if rec.get("since"):
        parts.append(f"since={clock(rec['since'])}")
    if rec.get("until"):
        parts.append(f"until={clock(rec['until'])}")
    if rec.get("set_by"):
        actor = rec.get("set_by_actor")
        # "set_by=<actor> via <door>" when the record names the actor; the raw
        # provenance token (e.g. remote:<i>:<a>) otherwise.
        parts.append(f"set_by={actor} via {str(rec['set_by']).split(':', 1)[0]}"
                     if actor else f"set_by={rec['set_by']}")
    if rec.get("reason"):
        parts.append(f"reason={rec['reason']}")
    if rec["mode"] == "adaptive" and rec.get("slid_at"):
        parts.append(f"slid={clock(rec['slid_at'])}")
    parts.append(beat)
    return " ".join(parts)


def pulse_interval(settings, level: str, base, now: datetime | None = None):
    """The base interval a pulse level schedules on, mode-adjusted. Under `max`
    the flow sensor runs at the lo end of its configured [lo, hi] - the boost
    wants tight feedback, and the configured floor is still the floor. Every
    other level and every other mode returns `base` unchanged."""
    try:
        if level == "flow" and isinstance(base, tuple) and effective_mode(settings, now) == "max":
            return (base[0], base[0])
    except Exception:
        pass                             # an unreadable mode store never adjusts
    return base


# --- adaptive: capacity signals slide the effective overlay ---------------------


def _adaptive_float(cfg: dict, key: str, default: float) -> float:
    """One adaptive tunable, fail-soft like the gaming_* keys: missing,
    unparsable or non-finite (nan/inf) config keeps the default; a finite number
    is the install's choice. A nan hold would never compare as elapsed and an inf
    one would pin the overlay forever, so neither is a usable choice."""
    raw = _power_float(cfg, key)
    return default if raw is None or not math.isfinite(raw) else raw


def _adaptive_hold(cfg: dict, key: str, default: float) -> float:
    raw = _adaptive_float(cfg, key, default)
    return max(0.0, raw)


def _limit_float(settings, key: str, default: float) -> float:
    """One configured [limits] number with the same missing/unset fallback shape
    mode_limits() uses; unreadable settings fail soft to the default, and so does
    a non-finite (nan/inf) value - the same rule _adaptive_float applies, since a
    nan floor never compares and an inf one pins the band at low forever."""
    try:
        value = float(getattr(getattr(settings, "limits", None), key, default) or default)
    except (TypeError, ValueError):
        return default
    return value if math.isfinite(value) else default


def _adaptive_max_gap(settings, cfg: dict) -> float:
    """The sampling gap past which adaptive_step restarts its hold clock:
    [power] adaptive_max_gap_s, but never less than ADAPTIVE_GAP_LIVENESS_MULTIPLE
    liveness intervals (the slow end of [pulse] liveness_minutes). A configured
    gap at or under the liveness cadence would reset the clock on every tick and
    the band could never move, so the floor keeps a slow liveness from silently
    freezing adaptive; an unreadable pulse config leaves the configured gap."""
    configured = _adaptive_hold(cfg, "adaptive_max_gap_s", ADAPTIVE_MAX_GAP_S_DEFAULT)
    try:
        interval_s = float(settings.pulse.liveness_minutes[1]) * 60.0
    except (AttributeError, IndexError, TypeError, ValueError):
        return configured
    if not math.isfinite(interval_s) or interval_s <= 0:
        return configured
    return max(configured, ADAPTIVE_GAP_LIVENESS_MULTIPLE * interval_s)


def _adaptive_target(settings, free_ram_gb: float, cpu_pct: float) -> str:
    """Map one measured capacity reading to adaptive's effective band:
    low below the RAM floor or at the CPU pressure ceiling, full only with room
    on both signals, normal in between. The checks are deliberately direct -
    flapping is prevented by the enter/exit holds in adaptive_step, not by
    hiding the measurement."""
    cfg = getattr(settings, "power", None) or {}
    floor = _adaptive_float(cfg, "adaptive_floor_free_ram_gb",
                            _limit_float(settings, "min_free_ram_gb",
                                         ADAPTIVE_FLOOR_FREE_RAM_GB_DEFAULT))
    room_ram = _adaptive_float(cfg, "adaptive_room_free_ram_gb",
                               ADAPTIVE_ROOM_FREE_RAM_GB_DEFAULT)
    pressure_default = _limit_float(settings, "max_cpu_pct", 0.0)
    if pressure_default <= 0:
        pressure_default = ADAPTIVE_PRESSURE_CPU_PCT_DEFAULT
    pressure_cpu = _adaptive_float(cfg, "adaptive_pressure_cpu_pct", pressure_default)
    room_cpu = _adaptive_float(cfg, "adaptive_room_cpu_pct",
                               min(ADAPTIVE_ROOM_CPU_PCT_DEFAULT, pressure_cpu))
    if free_ram_gb < floor or cpu_pct >= pressure_cpu:
        return "low"
    if free_ram_gb >= room_ram and cpu_pct < room_cpu:
        return "full"
    return "normal"


def _signal_number(value) -> float:
    """A seam value or zero-arg probe as a float. adaptive_step evaluates the
    probe only after the mode check, so non-adaptive installs never pay for it."""
    return float(value() if callable(value) else value)


def _write_adaptive_slide(settings, rec: dict, effective: str, reason: str,
                          now: datetime) -> dict | None:
    """Rewrite only the adaptive record's effective band and its slide fields.
    `since`, `until`, `set_by`, `set_by_actor` and `reason` stay the human mode
    record's own - a slide is not a new mode, so it must never erase an expiry
    Robert set nor who put the install in adaptive and why. The slide's own
    provenance lands beside them: `slid_by` ("auto-adaptive"), `slid_at` and
    `slide_reason` (the signal values). The probes can take long enough for a
    human write to land, so re-read before replacing the file; a changed or
    unreadable record aborts the slide instead of being overwritten."""
    latest = read_raw(settings)
    if latest != rec:
        return None
    updated = dict(rec)
    updated.update({"mode": "adaptive", "effective": effective,
                    "effective_since": now.isoformat(),
                    "slid_by": SLID_BY, "slid_at": now.isoformat(),
                    "slide_reason": reason})
    _write_record(_path(settings), updated)
    return updated


def adaptive_step(settings, state: dict, free_ram_gb, cpu_pct,
                  now: datetime | None = None) -> list[str]:
    """One tick of the adaptive-power state machine; returns log lines for
    levels.liveness. `free_ram_gb` and `cpu_pct` may be measurements or zero-arg
    probes (resources.free_ram_gb / resources.cpu_load_pct in production).

    The recorded mode is entered only by a human (`agentflow power adaptive`).
    While that record reads `adaptive`, readings must stay tighter than the
    current band for [power] adaptive_enter_s before tightening toward `low`, or
    looser than it for adaptive_exit_s before loosening toward `full`; the slide
    goes to the band closest to the current one seen during that streak. Only a
    transition writes power.json, and the write preserves the mode's own
    since/until/set_by/set_by_actor/reason while stamping slid_by="auto-adaptive",
    slid_at and the signal values in slide_reason. Any other recorded mode is a
    human boundary this function never crosses."""
    now = now or datetime.now().astimezone()
    rec = read_raw(settings, now)        # raw: even an unknown mode is a human boundary
    if rec is None or rec.get("mode") != "adaptive":
        state.pop("adaptive", None)
        return []
    try:
        free = _signal_number(free_ram_gb)
        cpu = _signal_number(cpu_pct)
    except Exception as exc:                                        # noqa: BLE001
        return [f"liveness: adaptive power signals unreadable ({exc}); slide skipped"]

    cfg = getattr(settings, "power", None) or {}
    target = _adaptive_target(settings, free, cpu)
    current_eff = _adaptive_effective(rec)
    rank = {"low": 0, "normal": 1, "full": 2}
    record_since = str(rec.get("since") or "")
    prior = state.get("adaptive") if isinstance(state.get("adaptive"), dict) else {}
    if prior.get("record_since") != record_since:
        prior = {}
    else:
        last_at = _parse_dt(prior.get("at"))
        max_gap = _adaptive_max_gap(settings, cfg)
        try:
            gap_s = (now - last_at).total_seconds() if last_at is not None else None
        except TypeError:
            gap_s = None
        if gap_s is None or gap_s < 0 or gap_s > max_gap:
            prior = {}

    def remember(direction: str, since: datetime, nearest: str) -> None:
        state["adaptive"] = {"target": target, "direction": direction, "nearest": nearest,
                             "band": current_eff, "since": since.isoformat(),
                             "at": now.isoformat(), "record_since": record_since,
                             "free_ram_gb": free, "cpu_pct": cpu}

    if target == current_eff:
        remember("steady", now, target)
        return []

    direction = "tighten" if rank[target] < rank[current_eff] else "loosen"
    # The clock runs while readings stay on one side of the current band; the
    # slide goes to the band closest to it seen since the clock started.
    continuous = (prior.get("band") == current_eff
                  and prior.get("direction") == direction)
    since = _parse_dt(prior.get("since")) if continuous else None
    nearest = target
    if since is not None and prior.get("nearest") in rank:
        nearest = min(target, prior["nearest"],
                      key=lambda band: abs(rank[band] - rank[current_eff]))
    since = since or now
    remember(direction, since, nearest)
    held_s = (now - since).total_seconds()
    tightening = direction == "tighten"
    hold_key = "adaptive_enter_s" if tightening else "adaptive_exit_s"
    hold = _adaptive_hold(cfg, hold_key,
                          ADAPTIVE_ENTER_S_DEFAULT if tightening else ADAPTIVE_EXIT_S_DEFAULT)
    if held_s < hold:
        return []
    reason = (f"free_ram_gb={free:.1f} cpu_pct={cpu:.1f} "
              f"target={nearest} held_s={held_s:.0f}")
    if _write_adaptive_slide(settings, rec, nearest, reason, now) is None:
        return []
    return [f"liveness: adaptive power sliding {current_eff}->{nearest} ({reason})"]


def auto_game_step(settings, state: dict, active: bool, reason: str,
                   now: datetime | None = None) -> list[str]:
    """One tick of the auto-gaming state machine; returns log lines for the
    caller (levels.liveness) to emit. state["game"] carries {"active", "since",
    "reason"} between ticks.

    A detected game must hold [power] game_enter_s before `gaming` is entered,
    and the all-clear must hold game_exit_s before `normal` is restored - and
    only an auto-detect record is ever cleared. A human's record protects: any
    mode, including one this binary does not know (a newer version's, say),
    blocks entry. `max` and `adaptive` are the exceptions - a game outranks a
    boost and outranks capacity sliding the same way, so the gaming record keeps
    the provenance "(was max until HH:MM)" or "(was adaptive(<effective>))" and
    the clear still lands on normal, never back on either predecessor."""
    now = now or datetime.now().astimezone()
    cfg = getattr(settings, "power", None) or {}
    gs = state.get("game") if isinstance(state.get("game"), dict) else {}
    since = _parse_dt(gs.get("since")) if gs.get("active") == active else None
    since = since or now
    state["game"] = {"active": active, "since": since.isoformat(), "reason": reason}
    held_s = (now - since).total_seconds()
    rec = read_raw(settings, now)        # raw: an unknown manual mode still protects
    manual = (rec is not None and rec.get("set_by") != "auto-detect"
              and rec.get("mode") not in ("max", "adaptive"))
    lines: list[str] = []
    if (active and not manual and held_s >= float(cfg.get("game_enter_s", 60))
            and current(settings, now) != "gaming"):
        enter_reason, note = reason, ""
        if rec is not None and rec.get("mode") == "max":
            enter_reason = (f"{reason} (was max until {clock(rec['until'])})"
                            if rec.get("until") else f"{reason} (was max)")
            note = " - replaced a max boost"
        elif rec is not None and rec.get("mode") == "adaptive":
            enter_reason = f"{reason} (was adaptive({_adaptive_effective(rec)}))"
            note = " - replaced adaptive mode"
        set_mode(settings, "gaming", set_by="auto-detect", reason=enter_reason, now=now)
        lines.append(f"liveness: game detected ({reason}); entering gaming power mode{note}")
    elif (not active and held_s >= float(cfg.get("game_exit_s", 300))
          and rec is not None and rec.get("mode") == "gaming"
          and rec.get("set_by") == "auto-detect"):
        set_mode(settings, "normal", set_by="auto-detect", reason="game cleared", now=now)
        lines.append("liveness: game cleared; auto-detect restoring normal power")
    return lines
