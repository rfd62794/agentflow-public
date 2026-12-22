"""spend.py's agent-totals rollup views (Agent_Totals_Rollup_Directive), split
under the 600-line ratchet (2026-10-08): the workspace directive index, the
(rows, parents) inputs, budgets/accrued/remaining, the anomaly signals and the
`budget tree|directives|types|remaining` text views.

The pieces that reach back into spend.py (`_seams`, `_agent_registry`,
`refresh`) are imported lazily inside the functions that use them, so this
module never spends a top-level import on the module that re-imports it.
spend.py re-imports every name below, so callers and monkeypatching tests
(spend.rollup_inputs, spend._inputs, spend.rollup_picture, ...) keep working
unchanged.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

TREE_SPANS = {"24h": timedelta(hours=24), "7d": timedelta(days=7)}


def _workspace_index(settings):
    """Every workspace repo's docs/directives/ as one directive_queue_mcp.spent.Index
    (Parent links, status logs, statuses, cap markers). Protected repos are never read;
    an unreadable or malformed file is skipped - a gap only leaves work top-level."""
    from directive_queue_mcp import scan_memo, spent
    out = spent.Index()
    try:
        repos = sorted(p for p in Path(settings.workspace).iterdir()
                       if (p / "docs" / "directives").is_dir())
    except OSError:
        return out
    for repo in repos:
        if repo.name in settings.protected:
            continue
        idx = scan_memo.index(repo)
        out.parents.update(idx.parents)
        out.logs.update(idx.logs)
        out.status.update(idx.status)
        out.caps.update(idx.caps)
    return out


def _directive_index(settings) -> tuple[dict[str, str], dict[tuple[str, str], list[str]]]:
    """({child slug: parent slug}, {(repo, file) lowercase: status log})."""
    idx = _workspace_index(settings)
    return idx.parents, idx.logs

def _devin_runs(settings, logs: dict, since: datetime | None, log_mtime) -> list[dict]:
    """Devin dispatch records with minutes and lineage (parent = approver, work = slug)."""
    from directive_queue_mcp import spent
    return spent.devin_runs(settings.dispatch_logs / "runs.jsonl", logs, since, log_mtime)


def _prices(settings) -> dict:
    """The models catalog snapshot's prices; none (no est-USD) when it is missing."""
    try:
        from agentflow_budget import rollup
        from agentflow_models import inventory
        cat = inventory.load_snapshot(settings.state_dir / "models")
        return rollup.prices_from_catalog(cat.to_dict()) if cat else {}
    except Exception:                                        # noqa: BLE001
        return {}


def _genai(settings):
    """The vendored genai-prices table unless `[usage] genai_prices = false` (on by
    default; with false est-USD is exactly what the catalog alone gives)."""
    try:
        from agentflow_budget import genai_prices
        return genai_prices.table_if_enabled(getattr(settings, "usage", None))
    except Exception:                                        # noqa: BLE001
        return None


def _inputs(settings, now: datetime, span: str | None = None, *, seams=None):
    """(rows, workspace index): this install's Claude rows from budget.json, Devin
    dispatch runs from runs.jsonl, and every workspace directive."""
    from agentflow_budget import rollup, store
    from agentflow_loop import spend
    cutoff = now - TREE_SPANS[span] if span in TREE_SPANS else None
    usages = store.load(settings.state_dir / "budget.json").get("usages") or []
    if cutoff is not None:
        def fresh(u):
            try:
                return datetime.fromisoformat(str(u.get("ts"))) >= cutoff
            except (TypeError, ValueError):
                return False
        usages = [u for u in usages if isinstance(u, dict) and fresh(u)]
    idx = _workspace_index(settings)
    log_mtime = getattr(seams, "log_mtime", None) or spend._seams().log_mtime
    runs = _devin_runs(settings, idx.logs, cutoff, log_mtime)
    rows = rollup.claude_rows(usages, _prices(settings), genai=_genai(settings)) \
        + rollup.devin_rows(runs)
    return rows, idx


def rollup_inputs(settings, now: datetime, span: str | None = None, *, seams=None):
    """(rows, parents) for the rollup views."""
    rows, idx = _inputs(settings, now, span, seams=seams)
    return rows, idx.parents


def budgets(settings) -> tuple[dict[str, float], dict[str, dict]]:
    """Configured budgets (T10): agentflow_budget.gates.budgets over [budget]."""
    from agentflow_budget import gates
    return gates.budgets(settings.budget)


def _devin_credits() -> float | None:
    try:
        from agentflow_models import usage
        per = usage.per_model()
    except Exception:                                        # noqa: BLE001
        return None
    return sum(u.credits for u in per.values()) if per else None


def accrued(settings, rows, specs: dict[str, dict], devin_credits=_devin_credits) -> dict:
    """{actor: accrued est-USD or None}: agentflow_budget.gates.accrued over [budget]."""
    from agentflow_budget import gates
    return gates.accrued(settings.budget, rows, specs, devin_credits)


def remaining_lines(settings, rows) -> list[str]:
    from agentflow_budget import rollup
    caps, specs = budgets(settings)
    if not caps:
        return []
    return [r.line() for r in rollup.remaining(caps, accrued(settings, rows, specs))]


def anomaly_rows(settings, rows, status: dict[str, str], now: datetime | None = None) -> list[str]:
    """T8: run the three detectors and append each newly-true condition to the overseer's
    brief as one attention line. A condition that still holds stays silent; one that
    clears is forgotten, so a recurrence is announced again. Returns every current
    signal (for the picture), not only the new ones."""
    from agentflow_budget import anomalies
    from agentflow_loop import brief
    b = settings.budget or {}
    found = anomalies.detect(rows, status, factor=float(b.get("fanout_factor", 2.0)),
                             share=float(b.get("subagent_share", 0.4)),
                             floor=int(b.get("retry_floor", 3)))
    quiet: list[str] = []
    try:                  # the agent-type scorecard's week-over-week lines, same fire-once state
        from agentflow_budget import scorecard
        runs, st, logs, cost, _tokens = _scorecard_inputs(settings, now or datetime.now().astimezone())
        found += scorecard.week_anomalies(runs, st, logs, cost, now or datetime.now(),
                                          min_n=int(b.get("anomaly_min_n", 15)),
                                          quiet=quiet)
    except Exception:                                    # noqa: BLE001
        pass
    path = settings.state_dir / "budget-anomalies.json"
    try:
        prev = json.loads(path.read_text(encoding="utf-8"))
        fired, had_quiet = prev.get("fired") or [], prev.get("insufficient") or []
    except (OSError, ValueError, AttributeError):
        fired, had_quiet = [], []
    new, keep = anomalies.fresh(found, fired)
    for a in new:
        brief.append(settings.brief_file, "budget-anomaly", a.text, now)
    if keep != sorted(fired) or quiet != had_quiet:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"fired": keep, "insufficient": quiet}),
                        encoding="utf-8")
    return [a.text for a in found]


def rollup_picture(settings, now: datetime, *, seams=None) -> dict:
    """What refresh() adds to budget-status.json for the web page (7-day window)."""
    from agentflow_budget import rollup
    rows, idx = _inputs(settings, now, "7d", seams=seams)
    return {"span": "7d", "agents": rollup.agent_table(rows),
            "remaining": remaining_lines(settings, rows),
            "anomalies": anomaly_rows(settings, rows, idx.status, now)}


def tree_text(settings, span: str = "24h", now: datetime | None = None) -> str:
    """`agentflow budget tree [24h|7d]`: agent -> children -> sources."""
    from agentflow_budget import rollup
    from agentflow_loop import spend
    now = now or datetime.now().astimezone()
    spend.refresh(settings, now)
    rows, _ = rollup_inputs(settings, now, span)
    lines = rollup.tree_lines(rows)
    if not lines:
        return f"no usage rows in the last {span}"
    return "\n".join([f"agent tree, last {span} (est. = API-equivalent, not billed)"] + lines)


def _resolve_work(settings, name: str) -> str:
    """A slug as given; Repo:File.md, or a File.md found in one workspace repo, -> its slug."""
    from agentflow_budget import lineage
    if not name.lower().endswith(".md"):
        return name
    if ":" in name:
        repo, file = name.split(":", 1)
        return lineage.directive_slug(repo, file)
    try:
        hits = [p.name for p in Path(settings.workspace).iterdir()
                if (p / "docs" / "directives" / name).is_file()]
    except OSError:
        hits = []
    return lineage.directive_slug(hits[0], name) if len(hits) == 1 else name


def directives_text(settings, which: str | None = None, now: datetime | None = None) -> str:
    """`agentflow budget directives [<slug>|<Repo:File.md>]`: cost per work item."""
    from agentflow_budget import rollup
    from agentflow_loop import spend
    now = now or datetime.now().astimezone()
    spend.refresh(settings, now)
    rows, parents = rollup_inputs(settings, now)
    only = _resolve_work(settings, which) if which else None
    lines = rollup.directive_lines(rows, parents, only=only)
    if not lines:
        return f"no recorded spend for {which}" if which else "no directive spend recorded"
    return "\n".join(["directive cost (self; incl. children = child directives, "
                      "retries, subagents)"] + lines)


def _scorecard_inputs(settings, now: datetime):
    """(runs, status, logs, cost, tokens) for agentflow_budget.scorecard."""
    from agentflow_loop import spend, spend_scorecard as sc
    rows, idx = _inputs(settings, now)
    return (sc.all_runs(settings), idx.status, idx.logs, sc.cost_fn(rows, idx.parents),
            sc.tokens_fn(settings, idx.parents, spend._agent_registry(settings)))


def types_text(settings, now: datetime | None = None) -> str:
    """`agentflow budget types`: the agent-type scorecard (Agent_Type_Scorecard)."""
    from agentflow_budget import scorecard
    now = now or datetime.now().astimezone()
    runs, status, logs, cost, tokens = _scorecard_inputs(settings, now)
    lines = scorecard.lines(scorecard.cards(runs, status, logs, cost, tokens=tokens))
    if not lines:
        return "no dispatched runs recorded yet"
    return "\n".join(["agent types (all recorded runs; est. = estimated, incl. child directives)"]
                     + lines)


def remaining_text(settings, now: datetime | None = None) -> str:
    """`agentflow budget remaining`: budget - accrued per configured actor."""
    now = now or datetime.now().astimezone()
    rows, _ = rollup_inputs(settings, now)
    lines = remaining_lines(settings, rows)
    return "\n".join(lines) if lines else "no budgets configured (uncapped)"
