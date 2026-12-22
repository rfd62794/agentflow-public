"""`agentflow brief`: append to or show the shared brief."""

from agentflow_loop import brief

from ._shared import load_settings

NAME = "brief"


def add_parser(sub) -> None:
    br = sub.add_parser("brief", help="append to or show the shared brief")
    br.add_argument("text", nargs="?")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    if args.text:
        brief.append(settings.brief_file, "cli", args.text)
    print(brief.render(settings.brief_file))
    return 0
