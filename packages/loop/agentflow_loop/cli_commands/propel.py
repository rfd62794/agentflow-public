"""`agentflow propel`: the roadmap propulsion engine."""

import json
import sys

from ._shared import load_settings

NAME = "propel"


def add_parser(sub) -> None:
    pp = sub.add_parser("propel", help="the roadmap propulsion engine")
    pp.add_argument("--stats", action="store_true",
                    help="success rates by kind and agent from the outcome ledger")
    pp.add_argument("--status", action="store_true",
                    help="read-only roadmap status: per milestone, each step with its queue "
                         "row's status and what blocks the exit")
    pp.add_argument("--root", default=None,
                    help="with --status: the checkout holding docs/ROADMAP.md "
                         "(default: <workspace>/<--repo>)")
    pp.add_argument("--repo", default="AgentFlow",
                    help="with --status: the repo name its evidence is keyed by "
                         "(default AgentFlow)")
    pp.add_argument("--json", action="store_true", help="with --status: machine-readable")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import propel
    if args.stats:
        print(propel.stats_text(settings.state_dir))
        return 0
    if args.status:
        from datetime import datetime
        from pathlib import Path

        from agentflow_loop import roadmap_exit
        root = Path(args.root) if args.root else Path(settings.workspace) / args.repo
        assessments, active = propel.status(settings, root, args.repo, datetime.now())
        if not assessments:
            print(f"propel: no roadmap at {root / 'docs' / 'ROADMAP.md'}", file=sys.stderr)
            return 2
        if args.json:
            from dataclasses import asdict
            print(json.dumps({"active": active,
                              "milestones": [asdict(a) for a in assessments]}, indent=1))
        else:
            print(roadmap_exit.render(assessments, active_id=active))
        return 0
    print("propel: pass --stats or --status; the tick runs the engine", file=sys.stderr)
    return 2
