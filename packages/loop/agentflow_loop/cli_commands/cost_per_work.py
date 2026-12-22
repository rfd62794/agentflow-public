"""`agentflow cost-per-work <readings.csv>`: dollars per unit of work between spend
readings, counted from the relay ledger, relay mail and (optionally) GitHub."""

NAME = "cost-per-work"


def add_parser(sub) -> None:
    from agentflow_loop import cost_per_work
    p = sub.add_parser("cost-per-work",
                       help="dollars per unit of work between spend readings: suite "
                            "runs, verdict/result mail and merged PRs per window, from "
                            "records the swarm already writes")
    cost_per_work.add_arguments(p)


def dispatch(args) -> int:
    from agentflow_loop import cost_per_work
    return cost_per_work.run(args)
