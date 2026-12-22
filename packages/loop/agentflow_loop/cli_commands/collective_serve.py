"""`agentflow collective-serve`: the tailnet fast-path endpoint - /status,
/command and /runs for peer installs."""

from ._shared import load_settings

NAME = "collective-serve"


def add_parser(sub) -> None:
    cs = sub.add_parser("collective-serve", help="the tailnet fast-path endpoint: "
                                                 "/status, /command and /runs for peer installs")
    cs.add_argument("--port", type=int, default=None,
                    help="override [collective] fastpath_port (default 8788)")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import collective_serve
    return collective_serve.serve(settings, port=args.port)
