"""`agentflow watch`: the read-only command-point HUD (runs, queue, feed, log
tail)."""

import sys

from ._shared import load_settings

NAME = "watch"


def add_parser(sub) -> None:
    sub.add_parser("watch", help="the read-only command-point HUD (runs, queue, feed, log tail)")


def dispatch(args) -> int:
    from agentflow_loop import watch_console
    rc = watch_console.ensure_console(sys.argv[1:])
    if rc is not None:
        return rc
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import watch
    return watch.main(settings)
