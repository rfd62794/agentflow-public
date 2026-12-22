"""`agentflow web`: serve the local website (board, queue, chat) on
127.0.0.1."""

from ._shared import load_settings

NAME = "web"


def add_parser(sub) -> None:
    wb = sub.add_parser("web", help="serve the local website (board, queue, chat) on 127.0.0.1")
    wb.add_argument("--port", type=int, default=8787)
    wb.add_argument("--open", action="store_true", help="open it in the browser")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_web import app
    return app.main(settings, port=args.port, open_browser=args.open)
