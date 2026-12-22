"""`agentflow statusline`: Claude Code statusLine - print the plan bar and log
a plan-usage snapshot (reads stdin)."""

NAME = "statusline"


def add_parser(sub) -> None:
    sub.add_parser("statusline", help="Claude Code statusLine: print the plan bar "
                                      "and log a plan-usage snapshot (reads stdin)")


def dispatch(args) -> int:
    # Runs inside Claude Code after every API response: keep the import
    # surface to agentflow_budget.statusline and never touch the loop.
    from agentflow_budget import statusline
    return statusline.cli()
