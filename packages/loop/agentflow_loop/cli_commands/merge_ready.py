"""`agentflow merge-ready`: verify every open PR locally and merge the
provably safe ones; dry run unless --apply."""

NAME = "merge-ready"


def add_parser(sub) -> None:
    mr = sub.add_parser("merge-ready", help="verify every open PR locally (agentflow verify) and merge "
                                            "the provably safe ones; dry run unless --apply")
    mr.add_argument("--apply", action="store_true", help="post the safe-merge line and merge (gh)")
    mr.add_argument("--limit", type=int, default=3, help="most merges per sweep (default 3)")
    mr.add_argument("--repo", default=".", help="the checkout to work from (default: here)")
    mr.add_argument("--slug", default=None, help="owner/repo (default: from the origin remote)")


def dispatch(args) -> int:
    # Settings-free like verify: a checkout, git and a logged-in gh are all it needs.
    from agentflow_loop import merge_ready
    return merge_ready.main(args)
