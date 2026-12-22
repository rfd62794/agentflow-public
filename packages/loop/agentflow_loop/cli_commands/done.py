"""`agentflow done`: remove your In-flight row from STATUS.md, commit and
push."""

NAME = "done"


def add_parser(sub) -> None:
    dn = sub.add_parser("done", help="remove your In-flight row from STATUS.md, commit and push")
    dn.add_argument("what")


def dispatch(args) -> int:
    # `claim` and `done` share one dispatch block on args.cmd; it lives in
    # claim.py verbatim rather than duplicated.
    from . import claim
    return claim.dispatch(args)
