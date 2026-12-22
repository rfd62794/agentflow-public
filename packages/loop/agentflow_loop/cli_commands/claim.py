"""`agentflow claim`: add your In-flight row to STATUS.md, commit and push it.

`claim` and `done` share one dispatch block on args.cmd - it lives here
verbatim; done's module delegates to it rather than duplicating it."""

import sys

from ._shared import load_settings

NAME = "claim"


def add_parser(sub) -> None:
    cm = sub.add_parser("claim", help="add your In-flight row to STATUS.md, commit and push it")
    cm.add_argument("what")
    cm.add_argument("--branch", default=None)


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import claims
    try:
        out = (claims.claim(settings, args.what, args.branch)
               if args.cmd == "claim" else claims.done(settings, args.what))
    except claims.ClaimError as exc:
        print(exc, file=sys.stderr)
        return 1
    print(out)
    return 0
