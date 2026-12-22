"""`agentflow tick`: run one tick."""

from ._shared import load_settings

NAME = "tick"


def add_parser(sub) -> None:
    sub.add_parser("tick", help="run one tick")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import tick
    print(tick.run(settings))
    return 0
