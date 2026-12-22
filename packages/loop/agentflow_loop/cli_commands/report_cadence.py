"""`agentflow report cadence` - the cadence experiment's daily line of five
numbers (weekly plan burn, rows reaching Review and their acceptance, median
Review age, plumbing blocks, Claude hand actions) beside the frozen baseline,
plus the spec s.3 verdict. Appends one line per day to
<state_dir>/cadence.jsonl; everything else is read-only, through
cadence_report's seams."""

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

BASELINE = "docs/state/cadence-baseline-2026-10-11.json"
LEDGER = "cadence.jsonl"
EXIT = {"pass": 0, "insufficient": 2, "fail-cost": 3, "fail-work": 3}


def add_arguments(p) -> None:
    """The `report cadence` flags on its subparser in cli_commands/report.py."""
    p.add_argument("--since", default=None, metavar="YYYY-MM-DD",
                   help="print and append every day from this date "
                        "(default: today only)")
    p.add_argument("--json", action="store_true")
    p.add_argument("--verdict", action="store_true",
                   help="also print the spec s.3 verdict over the ledger and "
                        "exit 0 pass / 3 fail / 2 insufficient days")


def _seams(settings) -> SimpleNamespace:
    """This install's real seams: plan-usage.jsonl in state_dir; queue status
    logs via overnight_report.load_entries (protected repos never read); the
    eval report via scorecard in-process, never a subprocess."""
    from agentflow_budget import snapshots
    from agentflow_loop import overnight_report, scorecard
    from directive_queue_mcp import config as qconfig
    state_dir = Path(settings.state_dir)
    protected = frozenset(getattr(settings, "protected", None)
                          or qconfig.PROTECTED_REPOS)
    workspace = getattr(settings, "workspace", None) or scorecard.workspace()

    def eval_report_json(since):
        rows_in = scorecard.collect(workspace, protected)
        return [r.as_dict() for r in scorecard.score(rows_in, "agent", since)]

    return SimpleNamespace(
        read_plan_usage=lambda: snapshots.read(state_dir / "plan-usage.jsonl"),
        eval_report_json=eval_report_json,
        queue_rows=lambda: overnight_report.load_entries(workspace, protected),
        now=lambda: datetime.now().astimezone(),
        state_dir=state_dir)


def _baseline() -> dict:
    """docs/state/cadence-baseline-2026-10-11.json; loaded, never recomputed."""
    from agentflow_loop.config import REPO_ROOT
    try:
        obj = json.loads((Path(REPO_ROOT) / BASELINE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return obj if isinstance(obj, dict) else {}


def _days(since: str | None, today: date) -> list[date]:
    """`--since` through today inclusive; no flag -> today only. Note a
    `--since` backfill scores later days into earlier rows (each past day's
    line is computed from today's data)."""
    if since is None:
        return [today]
    try:
        start = date.fromisoformat(since)
    except ValueError:
        return []
    if start > today:
        return []
    return [start + timedelta(days=i) for i in range((today - start).days + 1)]


def main(settings, args) -> int:
    from agentflow_loop import cadence_report as cr
    seams = _seams(settings)
    ledger = seams.state_dir / LEDGER
    baseline = _baseline()
    days = _days(getattr(args, "since", None), seams.now().date())
    if not days:
        print("report cadence: --since wants YYYY-MM-DD no later than today")
        return 2
    for day in days:
        line = cr.line_for(day, seams)
        cr.append(line, ledger)
        print(json.dumps(line, sort_keys=True) if getattr(args, "json", False)
              else cr.render(line, baseline))
    if not getattr(args, "verdict", False):
        return 0
    v = cr.verdict(cr.load_lines(ledger), baseline)
    print(f"verdict: {v.status}"
          + (f" ({'; '.join(v.reasons)})" if v.reasons else ""))
    return EXIT.get(v.status, 2)
