"""`agentflow decisions`: what is waiting on you, numbered for decide."""

from ._shared import load_settings

NAME = "decisions"


def add_parser(sub) -> None:
    sub.add_parser("decisions", help="what is waiting on you, numbered for decide")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import tick
    print(tick.decisions_text(settings))
    return 0
