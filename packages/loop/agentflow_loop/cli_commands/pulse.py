"""`agentflow pulse`: run whichever pulse levels are due (liveness, flow,
attention, full)."""

from ._shared import load_settings

NAME = "pulse"


def add_parser(sub) -> None:
    pu = sub.add_parser("pulse", help="run whichever pulse levels are due (liveness, flow, attention, full)")
    pu.add_argument("--why", action="store_true",
                    help="run nothing; say when each level is next due and why")
    pu.add_argument("--serve", action="store_true",
                    help="the long-running supervisor: pulse levels every interval, "
                         "heartbeat each tick (`agentflow up` starts this detached)")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    import json
    from agentflow_loop import levels
    if args.serve:
        from agentflow_loop import shell_launcher
        return shell_launcher.serve(settings)
    if args.why:
        print(levels.why(settings))
        return 0
    print(json.dumps(levels.run(settings), default=str))
    return 0
