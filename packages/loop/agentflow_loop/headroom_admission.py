"""Headroom-based admission tightening (part D of
docs/specs/2026-10-11-machine-resource-profile.md), behind
`[profile] admission` (default false).

power.mode_limits() calls apply() through one guarded call at its end; the
safety rules live in tighten_for_headroom() and only here:

- Opt-in: enabled() is true only when the parsed [profile] table carries
  the literal `admission = true` - "yes", 1 or any other truthy value is
  OFF (the fail-soft parse: anything not exactly true is false).
- It applies only when a Headroom was computed from a RUNNING profiled
  app - the model's session-p90 basis, never the hour-of-week fallback -
  with confidence other than "low". A missing profile, no running app or
  a thin series returns the input limits unchanged (the gaming overlay's
  constants stay the behaviour in every other case).
- When it applies, each of the three fields the gaming overlay also
  touches lands at the evidence-based value bounded by the install's
  BASE limits (the configured limits with no mode overlay) and the hard
  bounds from power.py:

    min_free_ram_gb      -> max(HARD_MIN_FREE_RAM_GB, base floor,
                                ram_total_gb - headroom.ram_free_gb
                                - HEADROOM_MARGIN_GB)
                            the directive's `total_ram - predicted_use
                            - headroom_margin`, where predicted_use is
                            the model's predicted FREE RAM: the floor
                            reserves the predicted busy side (OS +
                            running apps) minus the margin - i.e. the
                            running app's footprint plus the margin once
                            OS_RESERVE_GB is folded in. A light game can
                            sit below the 4.0 gaming constant, a heavy
                            one lands above it.
    max_cpu_pct          -> min(HARD_MAX_CPU_PCT, base ceiling - or the
                                hard cap when unset,
                                headroom.cpu_free_pct - CPU_MARGIN_PCT)
                            = `100 - predicted_cpu - cpu_margin` of the
                            directive. The evidence side floors at
                            MIN_CPU_CEILING_PCT: a computed value <= 0
                            would read as "CPU gate off" to _cpu_slots /
                            resources_ok, which is a loosening, never
                            allowed.
    max_concurrent_agents -> min(base ceiling, slots the headroom
                                supports at the configured per-agent
                                costs); never below 1 unless the mode
                                already forced 0.

- Net property (the safety invariant): for every field the result is at
  least as tight as the BASE configured limits and inside the hard
  bounds. The gaming overlay's own numbers are NOT a lower bound on
  tightness - the model may land on either side of them - but nothing
  lands looser than the configured base, and a mode may only tighten,
  never loosen, a budget. (`max` never reaches this hook: mode_limits
  returns _max_limits() before the call site, unchanged - the boost is
  Robert's explicit raise.)
- Fail-soft: every piece sits behind `seams` (profile snapshot, machine
  totals, predict) and any exception anywhere returns the input limits;
  telemetry never raises into the gate.
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

#: The horizon apply() asks the model for, in minutes.
HORIZON_MIN = 60

#: The margins the evidence-based values hold back beyond the model's
#: raw prediction (the directive's headroom_margin / cpu_margin).
HEADROOM_MARGIN_GB = 1.0
CPU_MARGIN_PCT = 10.0

#: The smallest CPU ceiling the evidence side may emit: <= 0 reads as
#: "gate off" to _cpu_slots/resources_ok - a loosening, never emitted.
MIN_CPU_CEILING_PCT = 1.0

#: The basis marker predict() stamps on the running-profiled-app path
#: ("<cat> <app> running: p90 ..."); the hour-of-week fallback and the
#: "no profile" answer both lack it and must never tighten anything.
_RUNNING_BASIS_MARK = " running:"


def enabled(settings) -> bool:
    """True only when [profile] admission is the literal `true`. Anything
    else - absent section, false, "yes", 1 - is off (fail-soft parse)."""
    cfg = getattr(settings, "profile", None)
    return isinstance(cfg, dict) and cfg.get("admission") is True


def _num(value):
    """float(value) or None - one tolerant read for every untrusted field."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _bound(hard, key, default) -> float:
    """One hard-bound entry out of `hard` (dict or object), positive else
    `default`."""
    try:
        value = hard.get(key) if isinstance(hard, dict) else getattr(hard, key)
        value = float(value)
        return value if value > 0 else default
    except (TypeError, ValueError):
        return default


def _slots(limits, free_gb, free_cpu) -> int:
    """The agents the predicted headroom carries at the limits' per-agent
    prices - the same slot arithmetic admission._ram_slots/_cpu_slots use
    (agent_ram_gb default 3.0 when the key is absent, <= 0 disables that
    bound; agent_cpu_pct default 25). A bound that cannot be computed is
    skipped; nothing computable prices at 0 slots."""
    best = None
    per_ram = getattr(limits, "agent_ram_gb", None)
    per_ram = 3.0 if per_ram is None else _num(per_ram)
    if per_ram and per_ram > 0 and free_gb is not None:
        best = int(free_gb // per_ram)
    per_cpu = _num(getattr(limits, "agent_cpu_pct", None)) or 25.0
    if per_cpu > 0 and free_cpu is not None:
        slots = int(free_cpu // per_cpu)
        best = slots if best is None else min(best, slots)
    return best if best is not None else 0


def tighten_for_headroom(base_limits, limits, headroom, hard):
    """`limits` (the mode-adjusted mode_limits output) tightened by the
    `headroom` evidence, bounded by `base_limits` (the configured limits
    with no overlay) and `hard` ({min_free_ram_gb, max_cpu_pct,
    ram_total_gb} - dict or attributes). Returns `limits` unchanged
    unless the Headroom came from a running profiled app at non-low
    confidence; otherwise a copy carrying only the three fields the
    gaming overlay also touches. Every other field passes through."""
    if headroom is None:
        return limits
    if str(getattr(headroom, "confidence", "low") or "low") == "low":
        return limits
    if _RUNNING_BASIS_MARK not in str(getattr(headroom, "basis", "") or ""):
        return limits
    hard_ram = _bound(hard, "min_free_ram_gb", 1.5)
    hard_cpu = _bound(hard, "max_cpu_pct", 95.0)
    total_gb = _bound(hard, "ram_total_gb", 0.0)
    free_gb = _num(getattr(headroom, "ram_free_gb", None))
    free_cpu = _num(getattr(headroom, "cpu_free_pct", None))
    overrides = {}
    if free_gb is not None and total_gb > 0:
        base_floor = float(getattr(base_limits, "min_free_ram_gb", 4.0) or 4.0)
        floor = max(hard_ram, base_floor,
                    total_gb - free_gb - HEADROOM_MARGIN_GB)
        if floor != _num(getattr(limits, "min_free_ram_gb", None)):
            overrides["min_free_ram_gb"] = floor
    if free_cpu is not None:
        base_ceil = _num(getattr(base_limits, "max_cpu_pct", None)) or 0.0
        ceil = min(hard_cpu, base_ceil if base_ceil > 0 else hard_cpu,
                   max(MIN_CPU_CEILING_PCT, free_cpu - CPU_MARGIN_PCT))
        if ceil != _num(getattr(limits, "max_cpu_pct", None)):
            overrides["max_cpu_pct"] = ceil
    try:
        base_agents = int(getattr(base_limits, "max_concurrent_agents", 0) or 0)
        mode_agents = int(getattr(limits, "max_concurrent_agents", 0) or 0)
    except (TypeError, ValueError):
        base_agents = mode_agents = 0
    if mode_agents > 0 and base_agents > 0:
        agents = max(1, min(base_agents, _slots(limits, free_gb, free_cpu)))
        if agents != mode_agents:
            overrides["max_concurrent_agents"] = agents
    return SimpleNamespace(**{**vars(limits), **overrides}) if overrides else limits


def _profile_snapshot(settings, now):
    """(profile, running app names, totals) - the default seams' IO half.

    Runs the store's incremental fold first so the profile's open-session
    set (the model's `running` input) reflects the newest samples, then
    attaches the sessions ledger (the model's caller-filled `sessions`
    seam) and reads the machine's RAM total once. All fail-soft: a
    missing state_dir or unreadable file yields an empty profile, an
    empty running set and no totals - apply() then returns the input."""
    from agentflow_loop import machine_profile_store as mps
    from agentflow_loop import machine_sampler_io as msio
    state_dir = getattr(settings, "state_dir", None)
    try:
        mps.update(state_dir, now)
    except Exception:                                                    # noqa: BLE001
        pass                                 # a stale profile still answers
    profile = mps.load(state_dir)
    try:
        profile["sessions"] = mps.read_sessions(state_dir)
    except Exception:                                                    # noqa: BLE001
        pass
    running = tuple(sorted(profile.get("open") or {}))
    mem = msio._mem_totals()
    totals = {"ram_total_gb": mem[0] / 1024.0} \
        if isinstance(mem, (list, tuple)) and len(mem) == 2 else {}
    return profile, running, totals


def default_seams():
    """The production probes apply() reads: the profile snapshot gatherer
    and headroom_model.predict itself."""
    from agentflow_loop import headroom_model
    return SimpleNamespace(snapshot=_profile_snapshot,
                           predict=headroom_model.predict)


def _predicted(settings, now, seams):
    """(headroom, hard) the model predicts for `now`, or None when there is no
    running profiled app / RAM total to predict from. The one computation
    apply() and busy() share - no second sampler, no second model. Raises on
    any probe failure; each caller supplies its own fail-soft."""
    seams = seams or default_seams()
    now = now if isinstance(now, datetime) else datetime.now().astimezone()
    profile, running, totals = seams.snapshot(settings, now)
    if not running:
        return None
    totals = totals if isinstance(totals, dict) else {}
    if not totals.get("ram_total_gb"):
        return None
    headroom = seams.predict(profile, now, tuple(running), totals, HORIZON_MIN)
    from agentflow_loop import power
    hard = {"min_free_ram_gb": power.HARD_MIN_FREE_RAM_GB,
            "max_cpu_pct": power.HARD_MAX_CPU_PCT,
            "ram_total_gb": totals.get("ram_total_gb")}
    return headroom, hard


def _applies(headroom) -> bool:
    """The rule tighten_for_headroom opens with: a Headroom from a RUNNING
    profiled app at non-low confidence (never the hour-of-week fallback)."""
    return (headroom is not None
            and str(getattr(headroom, "confidence", "low") or "low") != "low"
            and _RUNNING_BASIS_MARK in str(getattr(headroom, "basis", "") or ""))


def busy(settings, now, *, seams=None) -> bool:
    """True when headroom admission would tighten right now: `[profile]
    admission = true` AND a running profiled app AND non-low confidence (the
    same rules apply() uses, via _predicted/_applies). Writes no decision state:
    the one side effect is the sampler's incremental profile fold, the same
    fold apply() makes. Admission off, no running app or low confidence is a
    provable "not busy" (False, today's behaviour). A probe that FAILS cannot
    prove the box idle, so it logs one line and answers True (fail closed:
    the caller serializes rather than risk three suites at once); it never
    raises."""
    if not enabled(settings):
        return False
    try:
        got = _predicted(settings, now, seams)
        return got is not None and _applies(got[0])
    except Exception as exc:                                             # noqa: BLE001
        print(f"headroom busy: sampler unavailable "
              f"({type(exc).__name__}: {exc}); treating the box as busy",
              flush=True)
        return True


def apply(settings, now, limits, *, seams=None):
    """mode_limits()'s headroom hook: the evidence-based replacement for
    the gaming overlay's flat numbers, or `limits` unchanged.

    The flag gate runs before any I/O - with `[profile] admission` unset
    or not literally true this returns the input object untouched. Any
    error in the fold, the model or the tightening returns `limits`;
    callers never see an exception."""
    if not enabled(settings) or limits is None:
        return limits
    base = getattr(settings, "limits", None)
    if base is None:
        return limits
    try:
        got = _predicted(settings, now, seams)
        if got is None:
            return limits
        return tighten_for_headroom(base, limits, got[0], got[1])
    except Exception:                                                    # noqa: BLE001
        return limits
