"""`agentflow dirt`: the repo dirt classifier - per-checkout dirt type,
verdict and evidence over the install's real state (Repo_Dirt_Classifier).
Report-only: it reads, never writes to a repo; resolution stays a human/
overseer act."""

from __future__ import annotations

from ._shared import load_settings

NAME = "dirt"


def add_parser(sub):
    p = sub.add_parser(
        "dirt",
        help="name each repo's uncommitted work and verdict (report-only)")
    p.add_argument("--budget", type=float, default=None, metavar="SECS",
                   help="cap the scan at SECS seconds; a cut scan says "
                        "partial instead of silently skipping repos")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import dirt_report
    for line in dirt_report.report_lines(settings, budget_s=args.budget):
        print(line)
    return 0
