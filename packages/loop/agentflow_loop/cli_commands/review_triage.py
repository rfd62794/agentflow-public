"""`agentflow review-triage`: label each Review directive row needs-pr /
needs-verify / needs-human / merge-ready from stored facts; read-only."""

from ._shared import load_settings

NAME = "review-triage"


def add_parser(sub) -> None:
    rt = sub.add_parser(
        "review-triage",
        help="label each Review directive row needs-pr / needs-verify / "
             "needs-human / merge-ready from stored facts (a report; exit 0)")
    rt.add_argument("--json", action="store_true",
                    help="print the labelled rows as a JSON list")
    rt.add_argument("--repo", default=".",
                    help="the checkout to work from (default: here)")
    rt.add_argument("--slug", default=None,
                    help="owner/repo (default: from the origin remote)")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import review_triage
    return review_triage.main(args, settings=settings)
