"""`agentflow merge-unblock`: every open PR in one bucket with one next action;
dry run unless --apply, and never a merge, an approval or a PR comment."""

from ._shared import load_settings

NAME = "merge-unblock"


def add_parser(sub) -> None:
    mu = sub.add_parser("merge-unblock",
                        help="sort every open PR into one bucket with one next action; "
                             "never merges; dry run unless --apply")
    mu.add_argument("--apply", action="store_true",
                    help="file missing verify requests for reviewed heads and write "
                         "the review work list (no merge, no approval, no comment)")
    mu.add_argument("--limit", type=int, default=3,
                    help="most verify requests filed per repo per run (default 3)")
    mu.add_argument("--repo", action="append",
                    help="a checkout path or repo name; repeatable (default: here)")
    mu.add_argument("--slug", default=None,
                    help="owner/repo (default: from the origin remote)")
    mu.add_argument("--all", action="store_true", help="list every PR under its bucket")
    mu.add_argument("--json", action="store_true", help="machine-readable output")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import merge_unblock
    return merge_unblock.main(args, settings=settings)
