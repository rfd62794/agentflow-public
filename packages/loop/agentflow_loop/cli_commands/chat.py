"""`agentflow chat`: the shared chat core - serve | answer <job> | say <text> |
--as <actor> <text>."""

import sys
from pathlib import Path

from ._shared import load_settings

NAME = "chat"


def add_parser(sub) -> None:
    ch = sub.add_parser("chat", help="the shared chat core: serve | answer <job> | "
                                     "say <text> | --as <actor> <text>")
    ch.add_argument("words", nargs="+")
    ch.add_argument("--as", dest="actor", default=None,
                    help="queue actor for this message (Tobor relays as tobor-chat); "
                         "default DQ_ACTOR, then AGENTFLOW_AGENT, then robert-claude")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    if args.actor is None:
        from directive_queue_mcp.service import cli_actor
        args.actor = cli_actor()
    from agentflow_chat import serve as chat
    if args.words[0] == "serve" and len(args.words) == 1:
        return chat.serve(settings)
    if args.words[0] == "answer" and len(args.words) == 2:
        chat.answer(settings, Path(args.words[1]))
        return 0
    if args.words[0] == "say":
        if len(args.words) < 2:
            print('usage: agentflow chat say --as <actor> "text"', file=sys.stderr)
            return 2
        print(chat.say(settings, args.actor, " ".join(args.words[1:])))
        return 0
    print(chat.cli_message(settings, " ".join(args.words), args.actor))
    return 0
