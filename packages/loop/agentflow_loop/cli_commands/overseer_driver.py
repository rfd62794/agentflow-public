"""`agentflow overseer-driver`: the hidden resident Devin overseer - one ACP
session per install, spawned and kept alive by the pulse's overseer level."""

from ._shared import load_settings

NAME = "overseer-driver"


def add_parser(sub) -> None:
    sub.add_parser("overseer-driver", help="the hidden resident Devin overseer: one ACP "
                                           "session per install (started by the pulse's "
                                           "overseer level)")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import overseer_driver
    return overseer_driver.main(settings)
