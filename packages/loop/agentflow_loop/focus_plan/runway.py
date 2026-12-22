"""focus --plan's runway count: drafts written, undirected steps, Devin-days.

The estimate is deliberately rough: S 0.25h / M 0.75h / L 2h over all pending
steps at 6 Devin-hours a day, rounded to the half day and labelled estimate.
When `propel_outcomes.jsonl` holds merged-step medians for the repo, the
per-kind medians replace the size table and the line says so.
"""

from __future__ import annotations

import json
import statistics
from pathlib import Path

SIZE_HOURS = {"S": 0.25, "M": 0.75, "L": 2.0}
HOURS_PER_DAY = 6.0
OUTCOMES_FILE = "propel_outcomes.jsonl"


def _row(step) -> tuple:
    """(size, kind, status, directive) for a Step object or a step dict."""
    if isinstance(step, dict):
        return step.get("size"), step.get("kind"), step.get("status"), step.get("directive")
    return step.size, step.kind, step.status, step.directive


def _steps(source) -> list:
    """Every step of a Roadmap object or a list of milestone dicts."""
    milestones = getattr(source, "milestones", source) or []
    out = []
    for m in milestones:
        out += m["steps"] if isinstance(m, dict) else m.steps
    return out


def pending(source) -> list:
    return [s for s in _steps(source) if _row(s)[2] == "pending"]


def undirected(source) -> list:
    """Pending steps with `directive: ''` - still waiting for a directive."""
    return [s for s in pending(source) if not _row(s)[3]]


def kind_minutes(state_dir, repo: str) -> dict | None:
    """Median minutes per kind from propel's outcome ledger, or None."""
    if not state_dir:
        return None
    try:
        rows = [json.loads(line) for line in
                (Path(state_dir) / OUTCOMES_FILE).read_text(encoding="utf-8")
                .splitlines() if line.strip()]
    except OSError:
        return None
    by_kind: dict[str, list] = {}
    for r in rows:
        if r.get("repo") == repo and r.get("result") == "merged" \
                and r.get("minutes") is not None:
            by_kind.setdefault(str(r.get("kind") or ""), []).append(float(r["minutes"]))
    return {k: statistics.median(v) for k, v in by_kind.items() if k and v} or None


def days(steps: list, medians: dict | None = None) -> float:
    """Devin-days over the steps, rounded to the half day."""
    hours = 0.0
    for s in steps:
        size, kind, _status, _d = _row(s)
        if medians and kind in medians:
            hours += medians[kind] / 60.0
        else:
            hours += SIZE_HOURS.get(size or "S", SIZE_HOURS["S"])
    return round(hours / HOURS_PER_DAY * 2) / 2


def line(drafts: int, undirected_n: int, d: float, used_stats: bool = False) -> str:
    tag = "estimate; propel --stats medians" if used_stats else "estimate"
    return (f"runway: {drafts} Draft directive(s), {undirected_n} undirected step(s), "
            f"~{d:g} Devin-day(s) ({tag})")


def report(drafts: int, additions: list, rm, state_dir, repo: str) -> str:
    """The runway line for a plan: existing pending steps plus the new skeleton's."""
    steps = pending(rm) + pending(additions)
    n = len(undirected(rm)) + len(undirected(additions))
    medians = kind_minutes(state_dir, repo)
    return line(drafts, n, days(steps, medians), medians is not None)
