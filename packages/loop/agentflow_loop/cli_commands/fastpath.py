"""`agentflow fastpath`: fast-path token maintenance - rotate."""

from ._shared import load_settings

NAME = "fastpath"


def add_parser(sub) -> None:
    fp = sub.add_parser("fastpath", help="fast-path token maintenance")
    fpsub = fp.add_subparsers(dest="fastpath_cmd", required=True)
    fpsub.add_parser("rotate", help="write a new fastpath token; the old one stays accepted "
                                    "for the grace window as <file>.prev")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import collective_serve
    return collective_serve.rotate(settings)
