"""`agentflow intro`: this install introduces itself."""

from ._shared import load_settings

NAME = "intro"


def add_parser(sub) -> None:
    intro_p = sub.add_parser("intro", help="this install introduces itself: what it is, what runs "
                                           "here, how to reach it, what is happening now")
    intro_p.add_argument("--send", action="store_true",
                         help="also post it to the mailbox as a hello to all")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import intro
    return intro.main(settings, send=args.send)
