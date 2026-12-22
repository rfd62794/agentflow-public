"""`agentflow decide <reply>`: answer a waiting decision."""

from ._shared import load_settings

NAME = "decide"


def add_parser(sub) -> None:
    dec = sub.add_parser("decide", help="answer a waiting decision")
    dec.add_argument("reply", help="e.g. 'retry 3' or 'drop 1,2' (the verbs the digest lists)")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import tick
    print(tick.apply_reply(settings, args.reply))
    return 0
