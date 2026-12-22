"""Inputs for the agent-type scorecard (`agentflow budget types`), split out of spend.py.

Pure helpers: spend.py gathers the ledger rows / index / registry and passes them in,
so this module never imports spend (no cycle).
"""
from __future__ import annotations

import json
from pathlib import Path


def all_runs(settings) -> list[dict]:
    """Every runs.jsonl record (not only the last per directive - retries count)."""
    try:
        text = (Path(settings.dispatch_logs) / "runs.jsonl").read_text(encoding="utf-8")
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def cost_fn(rows, parents):
    """slug -> estimated $ incl. child directives (None when nothing is priced)."""
    from agentflow_budget import rollup

    def cost(slug: str) -> float | None:
        _, incl = rollup.work_totals(rows, slug, parents)
        priced = [s for s in incl.by_source.values() if s.unpriced < s.rows]
        return sum(s.est_usd for s in priced) if priced else None
    return cost


def tokens_fn(settings, parents, registry):
    """slug -> context tokens per accepted directive (None when none recorded).

    tokens_by_work is joined through the spawn records' work_id (a headless run's
    flat transcript registers its session id -> directive slug there); child
    directives' tokens charge to their parent, the same inclusion the $ column uses.
    """
    from agentflow_budget import context as budget_context
    from agentflow_budget import store
    state = store.load(settings.state_dir / "budget.json")
    by_work = budget_context.tokens_by_work(state, registry=registry)
    children: dict[str, list[str]] = {}
    for child, parent in parents.items():
        children.setdefault(parent, []).append(child)

    def tokens(slug: str) -> int | None:
        found = [by_work[k] for k in [slug, *children.get(slug, ())] if k in by_work]
        return sum(found) if found else None
    return tokens
