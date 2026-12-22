"""`agentflow pr-precheck`: the free check before any agent spends on a PR - stale or
conflicting base, files over the size limit, the fast structural tests (no model)."""

NAME = "pr-precheck"


def add_parser(sub) -> None:
    pp = sub.add_parser("pr-precheck", help="free check before an agent works on a PR: stale or "
                                            "conflicting base, oversized files, structural tests "
                                            "(git + one quick pytest, no model)")
    pp.add_argument("ref", help="the branch or commit to check (e.g. origin/my-branch)")
    pp.add_argument("--base", default="origin/main",
                    help="the ref the PR merges into (default: origin/main)")
    pp.add_argument("--repo", default=".", help="the checkout to work from (default: here)")
    pp.add_argument("--max-behind", type=int, default=50,
                    help="warn when the ref is more than this many commits behind the base")
    pp.add_argument("--test", action="append", default=None,
                    help="a pytest target to run instead of the built-in structural list "
                         "(repeatable)")
    pp.add_argument("--no-tests", action="store_true",
                    help="git checks only: skip the structural tests")
    pp.add_argument("--json", action="store_true", help="print the report as JSON")


def dispatch(args) -> int:
    # Settings-free: a checkout, git and the interpreter running this command.
    from agentflow_loop import pr_precheck
    return pr_precheck.main(args)
