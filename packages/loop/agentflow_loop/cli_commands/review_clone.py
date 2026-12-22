"""`agentflow review-clone`: read-only clone of another install's ref for
review."""

import sys

from ._shared import load_settings

NAME = "review-clone"


def add_parser(sub) -> None:
    rc = sub.add_parser("review-clone", help="read-only clone of another install's ref for "
                                             "review: <owner/repo> <ref> [--account GH_USER] "
                                             "lands under <state_dir>/review-clones/; --gc "
                                             "deletes clones older than 24h")
    rc.add_argument("owner_repo", nargs="?", default=None)
    rc.add_argument("ref", nargs="?", default=None)
    rc.add_argument("--account", default=None,
                    help="authenticate this one clone as this gh user "
                         "(default: gh's own active account)")
    rc.add_argument("--gc", action="store_true",
                    help="collect review clones older than 24h (once a day)")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from datetime import datetime
    from agentflow_loop import review_clone
    now = datetime.now()
    if args.gc:
        if not review_clone.due(settings, now):
            print("nothing to collect")
            return 0
        out = review_clone.gc(settings, now=now)
        review_clone.mark_done(settings, now)
        for path in out["removed"]:
            print(path)
        if not out["removed"]:
            print("nothing to collect")
        return 0
    if not (args.owner_repo and args.ref):
        print("usage: agentflow review-clone <owner/repo> <ref> [--account GH_USER] "
              "| agentflow review-clone --gc", file=sys.stderr)
        return 2
    result = review_clone.clone(settings, args.owner_repo, args.ref,
                                account=args.account)
    if "error" in result:
        print(f"review-clone: {result['error']}", file=sys.stderr)
        return 1
    print(result["path"])
    print(f"diff base: {result['base_sha'] or '(no common history)'} "
          f"({result['default_branch']})")
    return 0
