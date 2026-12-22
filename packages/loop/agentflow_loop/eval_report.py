"""Eval section builder: reads evals.jsonl and summarizes fair trials by config."""

from __future__ import annotations

from datetime import datetime, timedelta

EVAL_WINDOW_DAYS = 7
EVAL_MIN_FAIR_TRIALS = 5


def _eval_ts_within(ts, cutoff: datetime) -> bool:
    """Check if trial timestamp is within window (naive local time, zone-aware handled)."""
    try:
        dt = datetime.fromisoformat(str(ts))
    except (TypeError, ValueError):
        return True
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt >= cutoff


def _eval_records() -> list[dict]:
    """Load all recorded trials; never raises (missing evals.jsonl -> empty list)."""
    try:
        from agentflow_loop import eval_run, eval_stats
        path = eval_run._state_dir() / "evals" / eval_run.EVALS_FILE
        return eval_stats.load(path)
    except Exception:  # noqa: BLE001
        return []


def build_eval_section(seams, now: datetime) -> tuple[tuple[dict, ...], str | None]:
    """Build (rows, top_infra) for Evals section: 7d window summarized per config."""
    from agentflow_loop import eval_stats
    get_records = getattr(seams, "eval_records", None)
    all_records = get_records() if get_records is not None else []
    cutoff = now - timedelta(days=EVAL_WINDOW_DAYS)
    records = [r for r in all_records if _eval_ts_within(r.get("ts"), cutoff)]
    rows = []
    for s in eval_stats.summarize(records, k=1):
        d = s.as_dict()
        if d["fair_trials"] < EVAL_MIN_FAIR_TRIALS:
            pass1 = f"not enough fair trials yet ({d['fair_trials']})"
        else:
            pass1 = (f"{d['fair_pass@1']:.0%} "
                     f"[{d['fair_pass@1_ci95'][0]:.0%}-{d['fair_pass@1_ci95'][1]:.0%}]")
        rows.append({"config": s.config, "trials": s.trials,
                     "fair_trials": d["fair_trials"], "pass1": pass1,
                     "infra_lost": d["infra_lost"]})
    reasons = eval_stats.infra_reasons(records)
    top_infra = None
    if reasons:
        name, n = max(reasons.items(), key=lambda kv: (kv[1], kv[0]))
        top_infra = f"{name} ({n}x)"
    return tuple(rows), top_infra
