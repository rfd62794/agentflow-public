"""Task-cost calibration by machine context (part F of
docs/specs/2026-10-11-machine-resource-profile.md), behind
`[profile] calibrate` (default false).

resource_sampler.typical_cost prices an agent run without knowing what
else was running; the machine samples allow "a devin pytest run costs X
RAM/CPU here WHILE a game is running". cost_by_context() joins
resource-runs.jsonl records (`at`, `seconds`, `agent_kind`, `peak_mb`,
`peak_cpu`) with the machine-samples.jsonl rows overlapping each run's
`[at - seconds, at]` window and attributes the run to the dominant
non-harness category present in at least half the overlapping rows
(`game`, `browser`, `ide`, ...; `idle` when no non-harness, non-`other`
group was present; `harness` and the `other` rollup never count - our
own load is priced by the run record itself and the rollup is in every
row). Output: `{(agent_kind, context): {ram_gb_p90, cpu_pct_p90, n}}`.

context_cost() returns one entry only when n >= min_samples (the
limits' typical_cost_min_samples). admission._typical_cost calls apply()
through one guarded hook; the calibrated figure may RAISE the per-agent
cost estimate freely and may LOWER it only down to the existing clamp
floor (flat guess x 0.5, the priced() floor) and never more than that
floor below the existing measured p90. The flag gate runs before any
I/O; any missing piece or raised exception returns the priced() figure
unchanged - calibration never breaks the price.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

#: How far back from `now` a machine sample counts as "the machine's
#: current context" (~4 rows at the sampler's 30 s default interval).
CURRENT_WINDOW_S = 120.0

#: Categories that never name a context: `harness` is our own load (the
#: run record already measures it) and `other` is the rollup present in
#: every row.
EXCLUDED_CATS = frozenset({"harness", "other"})

#: The context label for runs whose overlapping rows held no real
#: non-harness category - "the machine was quiet otherwise".
IDLE = "idle"


def calibrate_enabled(settings) -> bool:
    """True only when [profile] calibrate is the literal `true` - the same
    fail-soft parse headroom_admission.enabled applies to `admission`."""
    cfg = getattr(settings, "profile", None)
    return isinstance(cfg, dict) and cfg.get("calibrate") is True


def _parse_ts(value):
    """machine_profile.parse_ts - an aware datetime or None."""
    try:
        from agentflow_loop import machine_profile
        return machine_profile.parse_ts(value)
    except Exception:                                                    # noqa: BLE001
        return None


def _row_cats(row) -> set:
    """The non-harness, non-`other` categories a machine-samples row's
    groups carry. An empty set means the row observed nothing real -
    the `idle` vote."""
    cats = set()
    groups = row.get("groups") if isinstance(row, dict) else None
    for grp in groups or []:
        if isinstance(grp, dict):
            cat = str(grp.get("cat") or "other")
            if cat not in EXCLUDED_CATS:
                cats.add(cat)
    return cats


def _dominant(cat_rows) -> str | None:
    """The dominant context over one row per sample: each row votes for
    every category it carries, or for `idle` when it carried none. The
    winner must be present in at least half the rows; ties resolve
    alphabetically for determinism. None when nothing reaches half - a
    run with no dominant context is unattributed, not guessed."""
    n = len(cat_rows)
    if not n:
        return None
    counts: dict[str, int] = {}
    for cats in cat_rows:
        for cat in (cats or {IDLE}):
            counts[cat] = counts.get(cat, 0) + 1
    best = max(sorted(counts), key=lambda c: counts[c])
    return best if counts[best] * 2 >= n else None


def current_context(sample_rows, now, window_s=CURRENT_WINDOW_S) -> str | None:
    """The dominant context over the sample rows in [now - window_s, now]
    - what the machine is doing right now. None when nothing recent or
    nothing dominant; calibration then changes nothing."""
    now = _parse_ts(now.isoformat()) if isinstance(now, datetime) \
        else _parse_ts(now)
    if now is None:
        return None
    try:
        cutoff = now - timedelta(seconds=float(window_s))
    except (TypeError, ValueError):
        cutoff = now - timedelta(seconds=CURRENT_WINDOW_S)
    cat_rows = []
    for row in sample_rows or []:
        if not isinstance(row, dict):
            continue
        ts = _parse_ts(row.get("ts"))
        if ts is not None and cutoff <= ts <= now:
            cat_rows.append(_row_cats(row))
    return _dominant(cat_rows)


def cost_by_context(run_records, sample_rows) -> dict:
    """{(agent_kind, context): {"ram_gb_p90", "cpu_pct_p90", "n"}} - each
    run record attributed to its overlapping window's dominant context,
    the p90s taken over that cell's peak_mb / peak_cpu (ram in GB)."""
    rows = []
    for row in sample_rows or []:
        if not isinstance(row, dict):
            continue
        ts = _parse_ts(row.get("ts"))
        if ts is not None:
            rows.append((ts, _row_cats(row)))
    rows.sort(key=lambda r: r[0])
    cells: dict[tuple, dict] = {}
    for rec in run_records or []:
        if not isinstance(rec, dict):
            continue
        end = _parse_ts(rec.get("at"))
        try:
            seconds = float(rec.get("seconds") or 0.0)
        except (TypeError, ValueError):
            seconds = 0.0
        if end is None or seconds <= 0:
            continue
        start = end - timedelta(seconds=seconds)
        ctx = _dominant([cats for ts, cats in rows if start <= ts <= end])
        if ctx is None:
            continue
        key = (str(rec.get("agent_kind") or ""), ctx)
        cell = cells.setdefault(key, {"ram_gb": [], "cpu_pct": [], "n": 0})
        cell["n"] += 1
        try:
            cell["ram_gb"].append(float(rec["peak_mb"]) / 1024.0)
        except (KeyError, TypeError, ValueError):
            pass
        try:
            cell["cpu_pct"].append(float(rec["peak_cpu"]))
        except (KeyError, TypeError, ValueError):
            pass
    from agentflow_loop import resource_sampler
    return {key: {"ram_gb_p90": resource_sampler.p90(cell["ram_gb"]),
                  "cpu_pct_p90": resource_sampler.p90(cell["cpu_pct"]),
                  "n": cell["n"]}
            for key, cell in cells.items()}


def context_cost(table, agent_kind, context_category, min_samples=None) -> dict | None:
    """The table's entry for (agent_kind, context_category), or None when
    absent or under the sample floor (default: resource_sampler's
    DEFAULT_MIN_SAMPLES - the same count priced() gates on)."""
    if min_samples is None:
        from agentflow_loop import resource_sampler
        min_samples = resource_sampler.DEFAULT_MIN_SAMPLES
    try:
        min_samples = max(1, int(min_samples))
    except (TypeError, ValueError):
        min_samples = 1
    entry = table.get((agent_kind, context_category)) \
        if isinstance(table, dict) else None
    if not isinstance(entry, dict) or int(entry.get("n") or 0) < min_samples:
        return None
    return entry


def _flat(limits, key, default) -> float:
    """The flat per-agent guess priced() anchors its clamp to."""
    try:
        return float(getattr(limits, key, default) or default)
    except (TypeError, ValueError):
        return float(default)


def _min_samples(limits) -> int:
    from agentflow_loop import resource_sampler
    try:
        return max(1, int(getattr(limits, "typical_cost_min_samples",
                                  resource_sampler.DEFAULT_MIN_SAMPLES)
                          or resource_sampler.DEFAULT_MIN_SAMPLES))
    except (TypeError, ValueError):
        return resource_sampler.DEFAULT_MIN_SAMPLES


def _merge_metric(calibrated, existing, flat) -> float:
    """The raise-free / lower-to-floor rule for one metric: a calibrated
    figure above the existing estimate always lands; below it the result
    is bounded by max(flat x 0.5, existing - flat x 0.5) - never under the
    priced() clamp floor, never more than that floor under the existing
    measured figure."""
    floor = flat * 0.5
    if calibrated is None:
        return existing
    return max(float(calibrated), floor, existing - floor)


def default_seams():
    """The production readers apply() uses: the two ledgers and the
    agent-kind mapping."""
    from agentflow_loop import ledgers, resource_sampler
    return SimpleNamespace(
        sample_rows=lambda state_dir: ledgers.read(state_dir,
                                                   "machine-samples")[0],
        run_records=lambda state_dir: resource_sampler.read_records(
            resource_sampler.runs_path(state_dir)),
        kind=resource_sampler.agent_kind)


def apply(settings, limits, agent, cost, *, seams=None, now=None):
    """admission._typical_cost's calibration hook: the priced() cost dict
    adjusted by the current context's measured p90s, or `cost` unchanged.

    Applies only when [profile] calibrate is literally true, the
    machine's current context names a table entry with n >=
    typical_cost_min_samples for this agent kind, and every piece read
    without error. Anything else - flag off, no context, no entry, a
    raised reader - returns `cost` as passed."""
    if not calibrate_enabled(settings) or not isinstance(cost, dict):
        return cost
    seams = seams or default_seams()
    try:
        state_dir = getattr(settings, "state_dir", None)
        now = now if isinstance(now, datetime) else datetime.now().astimezone()
        rows = seams.sample_rows(state_dir)
        ctx = current_context(rows, now)
        if ctx is None:
            return cost
        entry = context_cost(
            cost_by_context(seams.run_records(state_dir), rows),
            seams.kind(agent), ctx, _min_samples(limits))
        if entry is None:
            return cost
        out = dict(cost)
        out["ram_gb"] = _merge_metric(entry.get("ram_gb_p90"),
                                    float(cost.get("ram_gb") or 0.0),
                                    _flat(limits, "agent_ram_gb", 1.5))
        out["cpu_pct"] = _merge_metric(entry.get("cpu_pct_p90"),
                                       float(cost.get("cpu_pct") or 0.0),
                                       _flat(limits, "agent_cpu_pct", 25.0))
        out["n"] = int(entry["n"])
        out["measured"] = True
        return out
    except Exception:                                                    # noqa: BLE001
        return cost
