"""`agentflow merge`: one gated, verified merge right now - a PR number or a
branch on any repo in the workspace. Dry run unless --apply; with no ref it
runs the merge-ready sweep itself."""

from ._shared import load_settings

NAME = "merge"


def add_parser(sub) -> None:
    mg = sub.add_parser("merge", help="one gated merge, verified locally first: "
                        "<repo> <pr-or-branch> - dry run unless --apply; no ref "
                        "runs the open-PR sweep (merge_ready.sweep itself)")
    mg.add_argument("repo", help="repo name under the workspace (or a checkout path)")
    mg.add_argument("refs", nargs="*", help="PR number(s) or branch name(s), "
                    "comma-separated or repeated; none = the open-PR sweep")
    mg.add_argument("--apply", action="store_true",
                    help="really merge: gh pr merge --match-head-commit for a PR, "
                         "an ff-only push of the verified head for a branch")
    mg.add_argument("--dry-run", action="store_true",
                    help="resolve and verify only; no side effects, no merge_log line")
    mg.add_argument("--base", default=None,
                    help="the target branch (default: the repo's default branch)")
    mg.add_argument("--limit", type=int, default=3,
                    help="most merges per run (default 3)")
    mg.add_argument("--remote", default=None,
                    help="restrict PR resolution to this remote's fork "
                         "(disambiguation when the number exists on several)")


def dispatch(args) -> int:
    # merge needs the install's settings: state_dir carries merge_log.jsonl (the
    # required evidence trail) and [publish]/queue access ride on it. A bare
    # clone can still `agentflow verify` a branch by hand.
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import safe_merge
    return safe_merge.main(args, settings=settings)
