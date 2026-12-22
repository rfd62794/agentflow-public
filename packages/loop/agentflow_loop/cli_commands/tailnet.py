"""`agentflow tailnet`: tailnet keys machine to machine - mint --for <install>
| join."""

from ._shared import load_settings

NAME = "tailnet"


def add_parser(sub) -> None:
    tn = sub.add_parser("tailnet", help="tailnet keys machine to machine, never by hand: "
                                        "mint --for <install> | join (docs/MAILBOX.md)")
    tn.add_argument("tailnet_cmd", choices=("mint", "join"))
    tn.add_argument("--for", dest="for_", default=None,
                    help="mint: the install to mint a key for (it gets it sealed, by mail)")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import tailnet
    return tailnet.main(settings, args)
