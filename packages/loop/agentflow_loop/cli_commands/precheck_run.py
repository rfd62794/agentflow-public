"""`agentflow precheck-run`: one review precheck worker - spawned detached by
the tick, never run by hand."""

from ._shared import load_settings

NAME = "precheck-run"


def add_parser(sub) -> None:
    pr = sub.add_parser("precheck-run", help="one review precheck worker - spawned detached "
                                             "by the tick, never run by hand")
    pr.add_argument("target", help="<repo>:<directive.md>")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import precheck
    return precheck.worker_main(settings, args.target)
