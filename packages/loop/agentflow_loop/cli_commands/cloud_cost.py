"""`agentflow cloud-cost`: one record per Google Cloud test run, priced from list prices,
rolled up per day and written into the usage ledger (docs/CLOUD_COST.md)."""

NAME = "cloud-cost"


def add_parser(sub) -> None:
    from agentflow_loop import cloud_cost_cli
    p = sub.add_parser("cloud-cost",
                       help="Google Cloud test runs: record one, import the backfill, the "
                            "daily cost rollup (busy, billed, idle) and the usage ledger "
                            "(docs/CLOUD_COST.md)")
    cloud_cost_cli.add_arguments(p)


def dispatch(args) -> int:
    from agentflow_loop import cloud_cost_cli
    return cloud_cost_cli.run(args)
