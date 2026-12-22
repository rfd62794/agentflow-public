"""`agentflow pr-conflicts`: map which open PRs conflict with each other and
with the base, read-only (git merge-tree)."""

NAME = "pr-conflicts"


def add_parser(sub) -> None:
    pc = sub.add_parser("pr-conflicts", help="map conflicts among the open PRs and "
                                             "against the base (git merge-tree, read-only)")
    pc.add_argument("--base", default="origin/main",
                    help="the ref every head is compared against (default: origin/main)")
    pc.add_argument("--refs", default=None,
                    help="comma-separated refs to map instead of discovering the open PRs")
    pc.add_argument("--json", action="store_true", help="print the map as JSON")
    pc.add_argument("--fetch", action="store_true",
                    help="git fetch -q origin first (the only network this command does)")
    pc.add_argument("--repo", default=".", help="the checkout to work from (default: here)")
    pc.add_argument("--slug", default=None, help="owner/repo (default: from the origin remote)")


def dispatch(args) -> int:
    # Settings-free like merge-ready: a checkout and git; gh only for open-PR discovery.
    from agentflow_loop import pr_conflicts
    return pr_conflicts.main(args)
