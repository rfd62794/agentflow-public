"""Shadow replay for Flow_Tail_Guarantee: what the slice plan would have done
over the flow passes a levels.json recorded.

Read-only: it opens the file it is given and never writes (point it at a copy
of the live levels.json, or at the live one - nothing is touched). Pure
beyond that read: no clock, settings or network.

    uv run python -m agentflow_loop.flow_slices_report <levels.json> [hard_stop_s]

The history keeps the last 20 flow passes with their last step and their
slowest steps. A hard stop at a `queue row <file>` step is exactly the case
the per-row budget turns into a one-row deferral with the tail still run; a
stop elsewhere (review_pr, judgment, tier-2) is the case the larger, measured
reserve and the prologue (which runs first, before any of it) address.
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

from agentflow_loop import flow_debt, flow_slices


def _load(path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def replay(path, hard_stop_s: float = 420.0) -> dict:
    """The replay as data: counts over the recorded passes and the plan's numbers."""
    state = _load(path)
    budget = state.get("flow_budget") if isinstance(state.get("flow_budget"), dict) else {}
    hist = budget.get("history") if isinstance(budget.get("history"), list) else []
    passes = [e for e in hist if isinstance(e, dict)][-flow_slices.KEEP:]
    stops = [e for e in passes if e.get("hard_stopped") is True]
    at_row = [e for e in stops if str(e.get("step") or "").startswith("queue row ")]
    other = [e for e in stops if e not in at_row]
    elapsed = sorted(flow_slices._f(e.get("elapsed_s")) for e in passes)
    pl = flow_slices.plan(state, hard_stop_s=hard_stop_s, elapsed_s=0.0)
    return {
        "passes": len(passes), "hard_stops": len(stops),
        "would_become_row_deferrals": len(at_row),
        "stops_elsewhere": dict(Counter(str(e.get("step") or "start") for e in other)),
        "median_elapsed_s": elapsed[len(elapsed) // 2] if elapsed else 0.0,
        "hard_stop_s": hard_stop_s, "tail_need_s": pl.tail_need_s,
        "prologue_budgets": pl.prologue_budgets, "queue_share_s": pl.queue_share_s,
        "row_p90_s": flow_slices.p90(state, "row:approved"),
        "tail_debt": flow_debt.tail_debt(state),
    }


def report(path, hard_stop_s: float = 420.0) -> str:
    r = replay(path, hard_stop_s)
    if not r["passes"]:
        return "flow slices (replay): no recorded flow passes"
    elsewhere = ", ".join(f"{k} x{v}" for k, v in sorted(r["stops_elsewhere"].items())) or "none"
    row = "n/a" if r["row_p90_s"] is None else f"{r['row_p90_s']:.0f}s"
    return (f"flow slices (replay): last {r['passes']} passes, median {r['median_elapsed_s']:.0f}s "
            f"of {hard_stop_s:.0f}s; hard stops {r['hard_stops']}, of which "
            f"{r['would_become_row_deferrals']} at a queue row (each would be a one-row "
            f"deferral with the tail still run) and the rest elsewhere ({elsewhere}); "
            f"tail need {r['tail_need_s']:.0f}s, prologue slices "
            + ", ".join(f"{k} {v:.0f}s" for k, v in r["prologue_budgets"].items())
            + f", queue share from a fresh start {r['queue_share_s']:.0f}s, row p90 {row}")


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print("usage: flow_slices_report <levels.json> [hard_stop_s]")
        return 2
    print(report(args[0], float(args[1]) if len(args) > 1 else 420.0))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
