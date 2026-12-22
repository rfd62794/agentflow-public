"""Pure slice planner for the flow level's tail (Flow_Tail_Guarantee).

The flow level's cheap, no-dispatch tail (queue bookkeeping sweep, propel status
sync, review_pr, judgment, snapshot, publish) was starved by per-row work. This
sizes its slices from measured durations kept in levels.json flow_budget.units.

MINIMAL LOCAL VERSION: the shared adaptive-timer service
(Adaptive_Timer_Service_Directive.md) replaces this record and these formulas.
No clock, file or settings access; malformed state reads as empty, and the
configured hard stop is the ceiling, never raised.
"""

from __future__ import annotations

from dataclasses import dataclass, field

KEEP = 20
OK, STARVED, STUCK = "ok", "starved", "stuck"
OUTCOMES = (OK, STARVED, STUCK)

#: The cheap, no-dispatch steps that run first inside the flow lock.
PROLOGUE_STEPS = ("bookkeeping", "propel")
#: Journal marks levels.flow notes when a prologue step starts; levels.run
#: reads them back from the step journal, so even a hard-stopped pass (whose
#: state snapshot is discarded) says which steps it reached.
MARKS = {"bookkeeping": "prologue bookkeeping", "propel": "prologue propel"}
#: The tail that follows queue maintenance; keys are tail:<step>.
TAIL_STEPS = ("review_pr", "judgment", "snapshot", "publish")

TAIL_FLOOR_S = 45.0          # today's _FLOW_MAINT_RESERVE_S
PROLOGUE_FLOOR_S = 10.0
PROLOGUE_CAP_S = 15.0
TAIL_CAP_FRACTION = 0.40
TAIL_MARGIN = 1.2
ROW_FLOOR_S = 30.0
MAX_DEFER_PASSES = 2
HEAVY_MARGIN = 1.25            # a heavy row's protected slice = its own p90 x this
ROW_KEEP = 8                 # per-row records kept: a stale high p90 ages out in 8 visits
QUEUE_MIN_S = 30.0           # the queue walk always gets at least one row floor of time
MAX_ROW_KEYS = 500           # per-row records kept in flow_budget.units (newest)


def _f(value, default=0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _budget(state) -> dict:
    """state["flow_budget"], replacing malformed state rather than raising."""
    if not isinstance(state, dict):
        return {}
    got = state.get("flow_budget")
    if not isinstance(got, dict):
        got = state["flow_budget"] = {}
    return got


def _sub(state, name: str) -> dict:
    budget = _budget(state)
    got = budget.get(name)
    if not isinstance(got, dict):
        got = budget[name] = {}
    return got


def _read(state, name: str) -> dict:
    """The read-only twin of _sub: never creates anything."""
    budget = state.get("flow_budget") if isinstance(state, dict) else None
    got = budget.get(name) if isinstance(budget, dict) else None
    return got if isinstance(got, dict) else {}


def record_unit(state, key: str, seconds, outcome: str = OK, *, keep: int = KEEP,
                at=None) -> None:
    """Append {s, outcome, at} to state["flow_budget"]["units"][key], capped."""
    if not isinstance(state, dict):
        return
    units = _sub(state, "units")
    rows = units.get(key)
    rows = list(rows) if isinstance(rows, list) else []
    rows.append({"s": _f(seconds), "outcome": outcome if outcome in OUTCOMES else OK,
                 "at": at.isoformat() if hasattr(at, "isoformat") else at})
    try:
        cap = max(1, int(keep))
    except (TypeError, ValueError):
        cap = KEEP
    units.pop(key, None)                  # re-insert: dict order is recency
    units[key] = rows[-cap:]
    stale = [k for k in units if str(k).startswith("row@")]
    for k in stale[:max(0, len(stale) - MAX_ROW_KEYS)]:
        del units[k]


def _ok_seconds(state, key: str) -> list[float]:
    rows = _read(state, "units").get(key)
    if not isinstance(rows, list):
        return []
    return [_f(r.get("s")) for r in rows[-KEEP:]
            if isinstance(r, dict) and r.get("outcome", OK) == OK]


def _quantile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, int(q * len(ordered) + 0.999999) - 1))]


def p90(state, key: str) -> float | None:
    """p90 of the last KEEP ok durations for key, or None with no ok history."""
    return _quantile(_ok_seconds(state, key), 0.90)


def p50(state, key: str) -> float | None:
    return _quantile(_ok_seconds(state, key), 0.50)


def cost(state, key: str, default_s: float) -> float:
    """p90 of recent ok durations, else default_s (cold start = today's value,
    never a guess shorter than the static one)."""
    got = p90(state, key)
    return default_s if got is None else got


@dataclass(frozen=True)
class Plan:
    tail_need_s: float
    queue_share_s: float
    prologue_budgets: dict = field(default_factory=dict)
    feasible: bool = True          # False: fixed costs + the static tail leave < queue_min_s
    note: str = ""                 # why the tail was squeezed, or why the plan is infeasible


def prologue_budget(state, step: str, floor_s=PROLOGUE_FLOOR_S, cap_s=PROLOGUE_CAP_S) -> float:
    got = p90(state, f"prologue:{step}")
    return max(floor_s, min(cap_s, 1.5 * got)) if got is not None else floor_s


def plan(state, *, hard_stop_s, elapsed_s, tail_floor_s=TAIL_FLOOR_S,
         prologue_floor_s=PROLOGUE_FLOOR_S, tail_cap_fraction=TAIL_CAP_FRACTION,
         prologue_pending=PROLOGUE_STEPS, queue_min_s=QUEUE_MIN_S) -> Plan:
    """tail_need = clamp(1.2 x sum of tail step costs, floor, cap x hard stop);
    queue_share = hard stop - elapsed - tail_need - the prologue budgets still
    to run (``prologue_pending``: pass () once the prologue has run, its real
    time is then already in elapsed_s). hard_stop_s is the ceiling, never raised.

    elapsed_s must be the time spent BEFORE the queue walk starts (watch, gates,
    prologue), never after it. The queue share is guaranteed at least queue_min_s:
    a measured tail bigger than the static floor is squeezed toward the floor to
    pay for it. If fixed costs + the static tail still leave less, the plan is
    INFEASIBLE (feasible False, queue_share_s clamped at 0, the tail kept at the
    static floor) and callers fall back to today's behaviour for that pass."""
    hard = max(0.0, _f(hard_stop_s))
    need = TAIL_MARGIN * sum(cost(state, f"tail:{s}", 0.0) for s in TAIL_STEPS)
    need = max(tail_floor_s, min(need, tail_cap_fraction * hard))
    need = min(need, hard)                    # a tiny hard stop is still the ceiling
    budgets = {s: prologue_budget(state, s, prologue_floor_s) for s in prologue_pending}
    fixed = _f(elapsed_s) + sum(budgets.values())
    share = hard - fixed - need
    if share >= queue_min_s:
        return Plan(need, share, budgets)
    floor = min(tail_floor_s, hard)
    squeezed = max(floor, hard - fixed - queue_min_s)
    if squeezed < need and hard - fixed - squeezed >= queue_min_s:
        return Plan(squeezed, hard - fixed - squeezed, budgets, True,
                    f"tail squeezed {need:.0f}s -> {squeezed:.0f}s for the {queue_min_s:.0f}s "
                    f"queue minimum")
    left = max(0.0, hard - fixed - floor)
    return Plan(floor, left, budgets, left >= queue_min_s,
                "" if left >= queue_min_s else
                f"fixed costs {fixed:.0f}s + static tail {floor:.0f}s leave {left:.0f}s of "
                f"{hard:.0f}s for the queue (< {queue_min_s:.0f}s)")


def row_class(status_label) -> str:
    return "row:approved" if str(status_label) == "Approved" else "row:other"


def p90_all(state, key: str) -> float | None:
    """p90 of the last KEEP durations of ANY outcome: the per-row record, so a
    chronically hung row raises its own cost (class costs stay ok-only)."""
    rows = _read(state, "units").get(key)
    vals = [_f(r.get("s")) for r in (rows[-KEEP:] if isinstance(rows, list) else [])
            if isinstance(r, dict)]
    return _quantile(vals, 0.90)


def own_cost(state, cls: str, row_key: str) -> float:
    """What admitting this row is expected to cost: its own p90 over every outcome
    (a chronically hung row raises its own), else the class cost of ok runs (0 on a
    cold start). A heavy row's history never inflates a light row's."""
    own = p90_all(state, f"row@{row_key}")
    return own if own is not None else cost(state, cls, 0.0)


row_cost = own_cost


def classify_row(state, cls: str, row_key: str, share_s, cap_s) -> tuple[str, float, float]:
    """('light' | 'heavy' | 'oob', p90, protected slice). Heavy: the row's own p90
    exceeds the pass's queue share, so as an ordinary row it would be deferred then
    abandoned. It gets min(1.25 x p90, cap_s) alone; cap_s is what the pass can
    give one row (hard stop - fixed costs - walk so far - the static tail floor).
    oob: even its bare p90 does not fit cap_s - it needs out-of-band dispatch (the
    full tick), not another abandon-and-roll-back cycle."""
    need = own_cost(state, cls, row_key)
    if share_s is None or cap_s is None or need <= share_s:
        return "light", need, 0.0
    if need > cap_s:
        return "oob", need, 0.0
    return "heavy", need, min(HEAVY_MARGIN * need, cap_s)


def reset_rows(state) -> int:
    """Drop every per-row record (and the class ok-costs inflated by the same rows):
    an operator reset after a fix lowers real row cost. Returns keys dropped."""
    units = _read(state, "units")
    gone = [k for k in units if str(k).startswith("row@") or str(k).startswith("row:")]
    for k in gone:
        del units[k]
    return len(gone)


def unit_budget_s(state, key: str, remaining_s, floor_s=ROW_FLOOR_S, row_key=None) -> float:
    """One row's wall clock: clamp(1.5 x p90, floor, remaining share); cold
    start (no history) = the remaining share. Never below the floor, so a
    spent share still gives the guaranteed unit a real bound."""
    room = max(_f(remaining_s), floor_s)
    got = p90(state, key)
    own = p90_all(state, f"row@{row_key}") if row_key else None
    got = max(got or 0.0, own or 0.0) or None
    return room if got is None else max(floor_s, min(1.5 * got, room))
