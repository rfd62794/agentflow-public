"""`agentflow triage`: one-time inventory of parent-less, stale directives."""

from ._shared import load_settings

NAME = "triage"


def add_parser(sub) -> None:
    tr = sub.add_parser("triage", help="one-time inventory of parent-less, "
                                       "stale directives")
    trg = tr.add_mutually_exclusive_group(required=True)
    trg.add_argument("--dry-run", action="store_true",
                     help="print candidates and everything else; write nothing")
    trg.add_argument("--apply", action="store_true",
                     help="move every candidate to Blocked via service.set_status")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import triage
    return triage.main(settings, args)
