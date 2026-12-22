"""`agentflow review-drain`: the Review pile's drain listing and review-claim
leases (Review_Pile_Drain_Directive)."""

from ._shared import load_settings

NAME = "review-drain"


def add_parser(sub) -> None:
    rd = sub.add_parser("review-drain",
                        help="the Review pile, oldest first; --claim takes a review lease")
    rd.add_argument("--claim", metavar="FILE",
                    help="take a review:<repo>/<file> lease on this Review row")
    rd.add_argument("--json", action="store_true", help="machine-readable output")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import review_drain
    from directive_queue_mcp import service
    return review_drain.run(settings, claim_file=args.claim,
                            as_json=bool(args.json),
                            actor=service.cli_actor())
