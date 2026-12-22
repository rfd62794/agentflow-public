"""`agentflow report overnight` - the three overnight numbers: prep minutes
(proxy), in-window blocks with the top death signatures, and morning
acceptance; one block per night, newest first, plus the 7-night trend.
Read-only - the queue's own status logs and death_events.jsonl, through
agentflow_loop.overnight_report."""

import json


def add_arguments(p) -> None:
    """The `report overnight` flags on its subparser in cli_commands/report.py."""
    p.add_argument("--days", type=int, default=7,
                   help="nights to show, newest first (default 7)")
    p.add_argument("--json", action="store_true")


def main(settings, args) -> int:
    from agentflow_loop import overnight_report
    rep = overnight_report.for_install(settings, days=max(1, args.days))
    print(json.dumps(rep, indent=2) if getattr(args, "json", False)
          else overnight_report.text(rep))
    return 0
