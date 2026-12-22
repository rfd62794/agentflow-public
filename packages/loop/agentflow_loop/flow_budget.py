"""Pure flow-level budget history and doctor-row helpers.

No clock, file or settings access lives here: levels.run passes the outcome it
already measured, and doctor passes the levels.json dict it already read. Every
helper treats malformed or missing state as empty so report rows never become a
new way for the pulse to fail.
"""

from __future__ import annotations

HISTORY_KEEP = 20
SKIP_FRACTION = 0.70
WARN_FRACTION = 0.85


def _float(value, default=0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def should_skip_review_pr(elapsed_s, limit_s, fraction=SKIP_FRACTION) -> bool:
    """True when the flow level has reached the skip fraction of its hard stop."""
    elapsed = _float(elapsed_s)
    limit = _float(limit_s)
    frac = _float(fraction, SKIP_FRACTION)
    return limit > 0 and elapsed >= limit * frac


def _review_record(state: dict) -> dict:
    """state["flow_budget"]["review_pr"], replacing malformed state rather than raising."""
    budget = state.get("flow_budget")
    if not isinstance(budget, dict):
        budget = state["flow_budget"] = {}
    rec = budget.get("review_pr")
    if not isinstance(rec, dict):
        rec = budget["review_pr"] = {}
    return rec


def review_pr_owed(state) -> bool:
    """True when the last returning flow pass skipped review_pr (owed first next pass)."""
    budget = state.get("flow_budget") if isinstance(state, dict) else None
    rec = budget.get("review_pr") if isinstance(budget, dict) else None
    return bool(isinstance(rec, dict) and rec.get("owed"))


def record_review_pr_skip(state: dict, now) -> None:
    """Count one skip and mark the pass owed. A hard-stopped flow pass discards its
    state snapshot, so the flag from the last returning pass is what stands."""
    rec = _review_record(state)
    total = int(_float(rec.get("skipped_total"))) + 1
    streak = int(_float(rec.get("skipped_streak"))) + 1
    rec.update({"owed": True, "skipped_total": total, "skipped_streak": streak,
                "last_skip_at": now.isoformat()})


def clear_review_pr_owed(state: dict) -> None:
    rec = _review_record(state)
    rec["owed"] = False
    rec["skipped_streak"] = 0


def _flow_budget(state_dict) -> dict:
    if not isinstance(state_dict, dict):
        return {}
    got = state_dict.get("flow_budget")
    return got if isinstance(got, dict) else {}


def _step_rows(steps) -> list[list]:
    rows = []
    for item in steps or ():
        try:
            name, seconds = item
        except (TypeError, ValueError):
            continue
        rows.append([str(name), _float(seconds)])
    return sorted(rows, key=lambda row: row[1], reverse=True)[:5]


def record_flow(state, *, at, elapsed_s, steps, hard_stopped, step, keep=HISTORY_KEEP) -> None:
    """Append one flow-pass entry to state["flow_budget"]["history"], capped at keep."""
    if not isinstance(state, dict):
        return
    budget = state.get("flow_budget")
    if not isinstance(budget, dict):
        budget = state["flow_budget"] = {}
    history = budget.get("history")
    history = list(history) if isinstance(history, list) else []
    when = at.isoformat() if hasattr(at, "isoformat") else str(at)
    history.append({
        "at": when,
        "elapsed_s": _float(elapsed_s),
        "hard_stopped": bool(hard_stopped),
        "step": str(step or "start"),
        "steps": _step_rows(steps),
    })
    try:
        cap = int(keep)
    except (TypeError, ValueError):
        cap = HISTORY_KEEP
    budget["history"] = history[-max(1, cap):]


def summarize(state_dict, limit_s) -> dict:
    """The window summary doctor_rows renders; malformed state reads as empty."""
    budget = _flow_budget(state_dict)
    raw_history = budget.get("history")
    entries = [e for e in raw_history or () if isinstance(e, dict)] \
        if isinstance(raw_history, list) else []
    elapsed = [_float(e.get("elapsed_s")) for e in entries]
    count = len(elapsed)
    max_elapsed = max(elapsed) if elapsed else 0.0
    avg_elapsed = sum(elapsed) / count if count else 0.0
    hard_stops = sum(1 for e in entries if e.get("hard_stopped") is True)

    slowest_name, slowest_s = "none", 0.0
    for entry in entries:
        steps = entry.get("steps")
        if not isinstance(steps, list):
            continue
        for row in steps:
            try:
                name, seconds = row
            except (TypeError, ValueError):
                continue
            seconds = _float(seconds)
            if seconds >= slowest_s:
                slowest_name, slowest_s = str(name), seconds

    review = budget.get("review_pr")
    review = review if isinstance(review, dict) else {}
    try:
        skipped = int(review.get("skipped_total") or 0)
    except (TypeError, ValueError):
        skipped = 0
    limit = _float(limit_s)
    if limit <= 0:
        limit = 0.0
    return {
        "count": count,
        "avg_elapsed_s": avg_elapsed,
        "max_elapsed_s": max_elapsed,
        "limit_s": limit or None,
        "max_pct": (max_elapsed / limit * 100.0) if limit else None,
        "hard_stops": hard_stops,
        "review_pr_skipped": skipped,
        "slowest_step": slowest_name,
        "slowest_step_s": slowest_s,
    }


def _fmt(seconds) -> str:
    value = _float(seconds)
    return str(int(round(value))) if abs(value - round(value)) < 0.05 else f"{value:.1f}"


def doctor_rows(state_dict, limit_s) -> list[tuple[bool, str]]:
    """One informational flow-budget row, not-ok once the window is near the cap."""
    summary = summarize(state_dict, limit_s)
    count = summary["count"]
    if not count:
        return []           # no history yet: the absent row is the clear signal
    limit = summary["limit_s"]
    limit_text = f" of {_fmt(limit)}s ({summary['max_pct']:.0f}%)" if limit else ""
    line = (f"flow budget: last {count} flows avg {_fmt(summary['avg_elapsed_s'])}s "
            f"max {_fmt(summary['max_elapsed_s'])}s{limit_text}, "
            f"hard stops {summary['hard_stops']} (last {count}), "
            f"review_pr skipped {summary['review_pr_skipped']}, "
            f"slowest step {summary['slowest_step']} {_fmt(summary['slowest_step_s'])}s")
    ok = not summary["hard_stops"]
    if limit and summary["max_elapsed_s"] >= limit * WARN_FRACTION:
        ok = False
    return [(ok, line)]
