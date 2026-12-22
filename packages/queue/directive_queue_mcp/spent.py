"""The queue-side `spent:` line (agent totals spec T6): what a directive cost, whole tree.

On the transition to Review the queue appends one summary to that status-log entry - per
source units plus est-USD across the directive's own runs and retries, the subagents they
spawned, and every child directive under it (Parent links). The queue computes it, not the
run: a run cannot see cost it incurs after it exits, and only the queue sees the whole
child tree.

Inputs are what the install already records: the budget reader's usage rows
(<state_dir>/budget.json, located through AGENTFLOW_CONFIG), the dispatch records in
runs.jsonl, and the repo's own docs/directives/. The arithmetic is agentflow_budget.rollup.
Everything here is best effort: a missing input, or agentflow_budget not installed, means
no `spent:` text - it never refuses or delays a Review.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from directive_queue_mcp import config
from directive_queue_mcp import queue_block as qb


@dataclass
class Index:
    """One repo's directives, keyed by directive slug (the rows' work_id)."""
    parents: dict[str, str] = field(default_factory=dict)            # child -> parent
    logs: dict[tuple[str, str], list[str]] = field(default_factory=dict)  # (repo, file)
    status: dict[str, str] = field(default_factory=dict)
    caps: dict[str, float] = field(default_factory=dict)             # est-usd-cap markers


def index(repo_root: Path) -> Index:
    """Parse every docs/directives/**/*.md once. Unreadable or malformed files are skipped."""
    from agentflow_budget import gates, lineage
    from directive_queue_mcp import scanner
    out = Index()
    repo_root = Path(repo_root)
    for f in sorted((repo_root / "docs" / "directives").rglob("*.md")):
        try:
            text = f.read_text(encoding="utf-8")
            qs = qb.parse(text)
        except Exception:                                    # noqa: BLE001
            continue
        if qs is None:
            continue
        # Keys and slugs are queue_name-keyed: a subdirectory row ('rebuild/Foo.md')
        # is its own lineage node, and its slug flattens the '/' to '-' exactly as
        # its dispatch branch does (directive_slug and branch_name flatten alike).
        name = scanner.queue_name(f)
        slug = lineage.directive_slug(repo_root.name, name)
        out.logs[(repo_root.name.lower(), name.lower())] = list(qs.log)
        out.status[slug] = qs.status or ""
        if qs.parent:
            out.parents[slug] = lineage.directive_slug(repo_root.name, qs.parent)
        cap = gates.marker(text, gates.CAP_MARKER)
        if cap is not None:
            out.caps[slug] = cap
    return out


def repo_index(repo_root: Path) -> tuple[dict[str, str], dict[tuple[str, str], list[str]]]:
    """({child slug: parent slug}, {(repo, file) lowercase: status log}) for one repo."""
    from directive_queue_mcp import scan_memo
    idx = scan_memo.index(repo_root)
    return idx.parents, idx.logs


def _log_mtime(log) -> datetime | None:
    try:
        return datetime.fromtimestamp(Path(log).stat().st_mtime).astimezone()
    except (OSError, TypeError, ValueError):
        return None


def _costs_index(costs_file: Path) -> dict[tuple[str, str, str], float]:
    """{(repo.lower(), file.lower(), started): wall_minutes} from costs.jsonl - only rows
    with a usable wall_minutes. A run costs.jsonl never measured (recorded before that
    ledger existed, or a write that failed) simply has no entry here, and the log-mtime
    heuristic below covers it exactly as it always did."""
    from directive_queue_mcp import costs as costs_mod
    out: dict[tuple[str, str, str], float] = {}
    for rec in costs_mod._records(Path(costs_file)):
        minutes, started = rec.get("wall_minutes"), rec.get("started")
        if minutes is None or not started:
            continue
        out[(str(rec.get("repo") or "").lower(), str(rec.get("file") or "").lower(),
            str(started))] = float(minutes)
    return out


def devin_runs(runs_file: Path, logs: dict, since: datetime | None = None,
               log_mtime=_log_mtime, costs_file: Path | None = None) -> list[dict]:
    """Devin dispatch records with minutes and lineage: parent = the approving actor from
    the directive's status log, work = its slug.

    Minutes come from costs.jsonl's own wall_minutes when this run has a matching record
    there (recorded once, at the moment the run actually ended - Per_Directive_Cost_
    Directive.md - the same number the queue's own `spent:` note now uses, so the two can't
    disagree); otherwise from the log-mtime heuristic (start to the dispatch log's last
    write), the fallback this reader always used, still needed for runs older than that
    ledger."""
    from agentflow_budget import devin as devin_mod, lineage
    costs_by_key = _costs_index(costs_file) if costs_file is not None else {}
    out = []
    for rec in devin_mod._records(Path(runs_file)):
        if not str(rec.get("agent") or "").startswith("devin"):
            continue
        start = devin_mod._started(rec)
        if start is None or (since is not None and start < since):
            continue
        log_key = (str(rec.get("repo") or "").lower(), str(rec.get("file") or "").lower())
        recorded = costs_by_key.get((*log_key, str(rec.get("started") or "")))
        if recorded is not None:
            minutes = recorded
        else:
            try:
                end = log_mtime(rec.get("log"))
            except Exception:                                    # noqa: BLE001
                end = None
            minutes = 0.0 if end is None else max(0.0, (end - start).total_seconds() / 60)
        lin = lineage.devin(rec, logs.get(log_key, []))
        out.append({"repo": rec.get("repo"), "file": rec.get("file"),
                    "started": rec.get("started"), "minutes": minutes,
                    "parent_id": lin.parent_id, "work_id": lin.work_id})
    return out


def _prices(state_file: Path) -> dict:
    try:
        from agentflow_budget import rollup
        raw = json.loads((state_file.parent / "models" / "models_catalog.json")
                         .read_text(encoding="utf-8"))
        return rollup.prices_from_catalog(raw if isinstance(raw, dict) else None)
    except Exception:                                        # noqa: BLE001
        return {}


def _genai():
    """The vendored genai-prices table unless AGENTFLOW_CONFIG's `[usage] genai_prices`
    is false (on by default; with false the catalog alone prices est-USD)."""
    try:
        from agentflow_budget import genai_prices
        return genai_prices.table_if_enabled(config.usage_section())
    except Exception:                                        # noqa: BLE001
        return None


def inputs(repo_root: Path, *, state_file: Path | None = None, runs_file: Path | None = None,
           log_mtime=_log_mtime, costs_file: Path | None = None):
    """(rows, index) for one repo, or None when this install records no usage (no
    budget.json, or agentflow_budget not installed)."""
    try:
        from agentflow_budget import rollup
        from agentflow_budget import store as budget_store
    except ImportError:
        return None
    state_file = state_file or config.budget_state_file()
    if state_file is None or not Path(state_file).exists():
        return None
    usages = budget_store.load(state_file).get("usages") or []
    from directive_queue_mcp import scan_memo
    idx = scan_memo.index(repo_root)
    runs_file = runs_file or config.DISPATCH_LOG_DIR / "runs.jsonl"
    # costs.jsonl is always runs.jsonl's sibling (directive_queue_mcp.costs.costs_path) -
    # a caller passing a test's own runs_file gets that test's own (usually absent) ledger,
    # never the live install's.
    costs_file = costs_file if costs_file is not None else Path(runs_file).parent / "costs.jsonl"
    runs = devin_runs(runs_file, idx.logs, log_mtime=log_mtime, costs_file=costs_file)
    return (rollup.claude_rows(usages, _prices(Path(state_file)), genai=_genai())
            + rollup.devin_rows(runs)), idx


def line(repo_root: Path, filename: str, *, state_file: Path | None = None,
         runs_file: Path | None = None, log_mtime=_log_mtime,
         costs_file: Path | None = None) -> str | None:
    """"spent: claude 1.2M units est. $3.40; devin 42 min est. n/a" for the directive's
    whole tree, or None when this install records no usage (no budget.json)."""
    try:
        got = inputs(repo_root, state_file=state_file, runs_file=runs_file, log_mtime=log_mtime,
                    costs_file=costs_file)
        if got is None:
            return None
        from agentflow_budget import lineage, rollup
        rows, idx = got
        return rollup.spent_line(
            rows,
            lineage.directive_slug(Path(repo_root).name, str(filename)),
            idx.parents)
    except Exception:                                        # noqa: BLE001
        return None
