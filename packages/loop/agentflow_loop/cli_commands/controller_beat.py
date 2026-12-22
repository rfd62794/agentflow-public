"""`agentflow controller-beat`: one hidden Claude controller beat - the worker
the pulse's controller level spawns when a trigger fires."""

from ._shared import load_settings

NAME = "controller-beat"


def add_parser(sub) -> None:
    parser = sub.add_parser("controller-beat", help="run one hidden Claude controller beat "
                                                    "(spawned by the pulse's controller level)")
    parser.add_argument("--force", action="store_true",
                        help="run without a trigger (lease and budget gates still apply)")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import controller_beat
    return controller_beat.main(settings, force=args.force)
