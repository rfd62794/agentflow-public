"""`agentflow controller-claim`: an interactive Claude session holds the
controller lease so hidden beats yield to it (`--release` drops it)."""

from ._shared import load_settings

NAME = "controller-claim"


def add_parser(sub) -> None:
    parser = sub.add_parser("controller-claim", help="hold the controller lease so hidden beats "
                                                     "yield (an interactive Claude session uses it); "
                                                     "--release drops it")
    parser.add_argument("--pid", type=int, default=None,
                        help="the process holding the lease (default: this one)")
    parser.add_argument("--ttl", type=int, default=None, help="lease seconds (default 3600)")
    parser.add_argument("--release", action="store_true")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import controller_beat
    return controller_beat.claim_cli(settings, args)
