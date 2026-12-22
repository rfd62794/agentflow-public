"""`agentflow report cost [--days N] [--repo R]`: is dispatch worth it, per directive.

Per_Directive_Cost_Directive.md (2026-09-26) - the 7-day benchmark
(docs/notes/2026-09-26-dispatch-benchmark-7d.md) found cost unmeasurable: only 26% of
directives carried a `spent: devin N min est.` tag, devin-usage.jsonl had 2 points all week,
and Claude supervision time was not recorded at all. Three readers, three different kinds of
"cost", none of them stored twice:

- **runs, wall minutes, requeues, outcome** come from directive_queue_mcp.costs.read() - the
  ledger service.set_status now appends to on every dispatched run's ending (v1 of this
  directive). Filtered to the window and, optionally, one repo.
- **supervision touches** are never stored (the directive itself says so): computed fresh
  for each directive from its own queue-block status log, at report time, by
  directive_queue_mcp.costs.supervision_touches.
- **tagged subagent count** comes from agentflow_budget.leases.read_tags() - the
  subagent-tags.jsonl sibling a tagged Claude subagent lease is appended to on release
  (also v1 of this directive); matched to a directive by its lineage slug, since leases are
  tagged with the same slug a controller would pass as work_id.

Follows daily_report.py's shape: a frozen Report dataclass a `build()` fills from seams, a
plain-text `render_text()`, and a thin `main(settings, args)` the CLI calls.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path


@dataclass(frozen=True)
class DirectiveCost:
    repo: str
    file: str
    slug: str
    runs: int
    requeues: int                          # max(0, runs - 1)
    wall_minutes_by_agent: dict[str, float]
    outcome: str                           # the most recent run's outcome
    supervision_touches: int | None        # None = the directive file could not be read
    tagged_subagents: int
    order_linked: bool                     # Parent resolves to a non-terminal Order


@dataclass(frozen=True)
class Report:
    since: datetime
    days: int
    repo: str | None
    directives: tuple[DirectiveCost, ...]
    total_wall_minutes_by_agent: dict[str, float]
    total_requeues: int
    total_supervision_touches: int
    total_tagged_subagents: int
    outcomes: dict[str, int]               # outcome -> count of directives ending that way
    self_work_share: float | None          # harness-wide self-work ratio; None = no data
    self_work_cap: float                   # [harness].self_work_share_max (default 0.2)
    self_work_total_minutes: float         # the share's denominator


def _directive_slug(repo: str, file: str) -> str:
    from agentflow_budget import lineage
    return lineage.directive_slug(repo, file)


def _agent_key(record: dict) -> str:
    """The agent this run's minutes are billed to: the recorded agent name, or its lane/
    model when the agent itself wasn't captured (older or malformed records), else "?"."""
    return str(record.get("agent") or record.get("lane") or record.get("model") or "?")


def _parse_ts(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _directive_state(workspace_root: Path, repo: str, file: str):
    """The directive's parsed queue state, or None when the file is gone or
    unreadable - a named gap, not a zero (Directive_Linter_Directive's own
    convention: "unavailable" must stay visibly different from "none"). One
    `store.read_state` per directive supplies both the status log (supervision
    touches) and the Parent row the order_linked column resolves."""
    path = Path(workspace_root) / repo / "docs" / "directives" / file
    try:
        from directive_queue_mcp import store
        return store.read_state(path)
    except Exception:                                                    # noqa: BLE001
        return None


def _tagged_counts(leases_file: Path, since: datetime) -> dict[str, int]:
    """{directive slug: tagged subagents released at or after `since`}."""
    from agentflow_budget import leases as leases_mod
    out: dict[str, int] = defaultdict(int)
    for tag in leases_mod.read_tags(leases_file):
        work_id = tag.get("work_id")
        if not work_id:
            continue
        ended = _parse_ts(tag.get("ended"))
        if ended is not None and ended.replace(tzinfo=None) < since.replace(tzinfo=None):
            continue
        out[str(work_id)] += 1
    return out


def build(workspace_root, now: datetime, *, settings, days: int = 7, repo: str | None = None,
         agent_leases_file: Path | None = None, log_dir: Path | None = None) -> Report:
    from directive_queue_mcp import costs, priority
    from agentflow_loop import self_work, triage
    since = now - timedelta(days=days)
    records = costs.read(log_dir)
    by_directive: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for rec in records:
        r, f = str(rec.get("repo") or ""), str(rec.get("file") or "")
        if not r or not f:
            continue
        if repo and r.lower() != repo.lower():
            continue
        ended = _parse_ts(rec.get("ended"))
        if ended is None or ended.replace(tzinfo=None) < since.replace(tzinfo=None):
            continue
        by_directive[(r, f)].append(rec)

    tagged = _tagged_counts(agent_leases_file, since) if agent_leases_file is not None else {}

    directives: list[DirectiveCost] = []
    total_by_agent: dict[str, float] = defaultdict(float)
    total_requeues = 0
    total_touches = 0
    total_tagged = 0
    outcomes: dict[str, int] = defaultdict(int)
    for (r, f), runs in sorted(by_directive.items()):
        runs = sorted(runs, key=lambda rec: str(rec.get("ended") or ""))
        by_agent: dict[str, float] = defaultdict(float)
        for rec in runs:
            minutes = rec.get("wall_minutes")
            if minutes is not None:
                by_agent[_agent_key(rec)] += float(minutes)
        requeues = max(0, len(runs) - 1)
        outcome = str(runs[-1].get("outcome") or "?")
        slug = _directive_slug(r, f)
        state = _directive_state(workspace_root, r, f)
        touches = costs.supervision_touches(list(state.log)) if state is not None else None
        status = priority.resolve_order_status(workspace_root, r,
                                               getattr(state, "parent", None))
        linked = status is not None and status not in triage.TERMINAL_ORDER_STATUSES
        tags = tagged.get(slug, 0)
        directives.append(DirectiveCost(
            repo=r, file=f, slug=slug, runs=len(runs), requeues=requeues,
            wall_minutes_by_agent=dict(by_agent), outcome=outcome,
            supervision_touches=touches, tagged_subagents=tags, order_linked=linked))
        for agent, minutes in by_agent.items():
            total_by_agent[agent] += minutes
        total_requeues += requeues
        if touches is not None:
            total_touches += touches
        total_tagged += tags
        outcomes[outcome] += 1

    try:
        picture = self_work.harness_picture(settings, now)
        share, sw_total = picture.share, picture.total_minutes
    except Exception:                                                    # noqa: BLE001
        share, sw_total = None, 0.0            # unreadable source never stops a report
    try:
        cap = float((getattr(settings, "harness", None) or {}).get(
            "self_work_share_max", 0.2))
    except (TypeError, ValueError):
        cap = 0.2                                # admission._self_work_hold's fallback

    return Report(since=since, days=days, repo=repo, directives=tuple(directives),
                  total_wall_minutes_by_agent=dict(total_by_agent),
                  total_requeues=total_requeues, total_supervision_touches=total_touches,
                  total_tagged_subagents=total_tagged, outcomes=dict(outcomes),
                  self_work_share=share, self_work_cap=cap,
                  self_work_total_minutes=sw_total)


# ---- render ------------------------------------------------------------------------------

def _fmt_minutes_by_agent(by_agent: dict[str, float]) -> str:
    if not by_agent:
        return "no wall minutes recorded"
    return "; ".join(f"{agent} {minutes:.0f} min" for agent, minutes in sorted(by_agent.items()))


def _self_work_line(report: Report) -> str:
    if report.self_work_share is None:
        return "self-work: no data in this window"
    return (f"self-work: {report.self_work_share:.1%} of "
            f"{report.self_work_total_minutes:.0f} min (cap {report.self_work_cap:.0%})")


def render_text(report: Report) -> str:
    lines = [f"Dispatch cost, last {report.days}d since {report.since:%Y-%m-%d %H:%M}"
            + (f" ({report.repo})" if report.repo else "")]
    if not report.directives:
        lines.append("no ended runs in this window")
        lines.append(_self_work_line(report))
        return "\n".join(lines)
    for d in report.directives:
        lines.append(f"\n{d.repo}/{d.file} ({d.slug})")
        lines.append(f"  runs: {d.runs}  requeues: {d.requeues}  outcome: {d.outcome}")
        lines.append(f"  wall minutes: {_fmt_minutes_by_agent(d.wall_minutes_by_agent)}")
        touches = "unavailable" if d.supervision_touches is None else str(d.supervision_touches)
        lines.append(f"  supervision touches: {touches}  tagged subagents: {d.tagged_subagents}")
        lines.append(f"  order-linked: {'yes' if d.order_linked else 'no'}")
    lines.append(f"\nTotals: {len(report.directives)} directives")
    lines.append(f"  wall minutes: {_fmt_minutes_by_agent(report.total_wall_minutes_by_agent)}")
    lines.append(f"  requeues: {report.total_requeues}  "
                 f"supervision touches: {report.total_supervision_touches}  "
                 f"tagged subagents: {report.total_tagged_subagents}")
    lines.append("  outcomes: " + ", ".join(
        f"{name} {n}" for name, n in sorted(report.outcomes.items(), key=lambda kv: (-kv[1], kv[0]))))
    lines.append(_self_work_line(report))
    return "\n".join(lines)


def main(settings, args) -> int:
    now = datetime.now()
    report = build(settings.workspace, now, settings=settings,
                   days=getattr(args, "days", 7) or 7,
                   repo=getattr(args, "repo", None),
                   agent_leases_file=settings.agent_leases_file)
    if getattr(args, "json", False):
        import json as json_mod
        print(json_mod.dumps({
            "since": report.since.isoformat(), "days": report.days, "repo": report.repo,
            "directives": [d.__dict__ for d in report.directives],
            "total_wall_minutes_by_agent": report.total_wall_minutes_by_agent,
            "total_requeues": report.total_requeues,
            "total_supervision_touches": report.total_supervision_touches,
            "total_tagged_subagents": report.total_tagged_subagents,
            "outcomes": report.outcomes,
            "self_work_share": report.self_work_share,
            "self_work_cap": report.self_work_cap,
        }, indent=1))
    else:
        print(render_text(report))
    return 0
