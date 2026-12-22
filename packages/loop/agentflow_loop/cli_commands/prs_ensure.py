"""`agentflow prs-ensure`: create the missing PR for every Review directive
whose branch is pushed; dry run unless --apply."""

NAME = "prs-ensure"


def add_parser(sub) -> None:
    pe = sub.add_parser("prs-ensure", help="create the missing PR for every Review directive "
                                           "whose branch is pushed; dry run unless --apply")
    pe.add_argument("--apply", action="store_true", help="pose the missing PRs (gh pr create)")
    pe.add_argument("--repo", default=".", help="the checkout to work from (default: here)")
    pe.add_argument("--slug", default=None, help="owner/repo (default: from the origin remote)")


def dispatch(args) -> int:
    # Settings-free like merge-ready: a checkout, git and a logged-in gh are all it needs.
    from agentflow_loop import prs_ensure
    return prs_ensure.main(args)
