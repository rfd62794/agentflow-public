"""`agentflow report improvement` - a read-only before/after report over two
fixed, non-overlapping windows, per install and fleet (the directive
Harness_Improvement_Before_After_Report_Directive.md): reached-Review rate,
sandbox-refusal share, judging reach and accepted-once-judged, plus merged-PR
throughput, main-red incidents, the review pile and the readiness gauge.
Pure computation lives in improvement_report; every I/O seam (queue logs,
git/gh, merge_log.jsonl, the evals exports) lives in
improvement_report_sources - this verb only wires them."""

import json
from datetime import datetime


def add_arguments(p) -> None:
    """The `report improvement` flags on its subparser in cli_commands/report.py."""
    p.add_argument("--before", required=True, metavar="YYYY-MM-DD..YYYY-MM-DD",
                   help="the earlier fixed window, inclusive days")
    p.add_argument("--after", required=True, metavar="YYYY-MM-DD..YYYY-MM-DD",
                   help="the later fixed window, inclusive days")
    p.add_argument("--json", action="store_true")
    p.add_argument("--workspace", default=None, help="the folder holding the repos "
                   "(default: WORKSPACE_ROOT, else this checkout's parent)")


def _window(text):
    """`YYYY-MM-DD..YYYY-MM-DD` -> (start, end) ISO strings, or None."""
    try:
        from datetime import date
        start, end = str(text).split("..", 1)
        return (date.fromisoformat(start.strip()).isoformat(),
                date.fromisoformat(end.strip()).isoformat())
    except (ValueError, AttributeError):
        return None


def main(settings, args) -> int:
    before, after = _window(args.before), _window(args.after)
    if before is None or after is None:
        print("report improvement: --before/--after want YYYY-MM-DD..YYYY-MM-DD")
        return 2
    from agentflow_loop import improvement_report as ir
    from agentflow_loop import improvement_report_sources as src
    from agentflow_loop import scorecard
    from directive_queue_mcp import config as qconfig
    protected = frozenset(getattr(settings, "protected", None)
                          or qconfig.PROTECTED_REPOS)
    workspace = scorecard.workspace(getattr(args, "workspace", None))
    attempts = scorecard.collect(workspace, protected)
    windows = {"before": before, "after": after}
    state_dir = getattr(settings, "state_dir", None)
    extras = {
        "readiness": src.readiness_summary(),
        "review_pile": src.review_pile(workspace, datetime.now(), protected),
        "merged_prs": {which: src.merged_prs_per_day(src.repo_root(), w,
                                                   src.default_runner,
                                                   attempts=attempts)
                       for which, w in windows.items()},
        "main_red": {which: src.main_red_incidents(state_dir, w)
                     for which, w in windows.items()} if state_dir else None,
    }
    try:
        rep = ir.build(attempts, before, after, extras=extras)
    except ValueError as exc:
        print(f"report improvement: {exc}")
        return 2
    print(json.dumps(rep, indent=2) if getattr(args, "json", False)
          else ir.render(rep))
    return 0
