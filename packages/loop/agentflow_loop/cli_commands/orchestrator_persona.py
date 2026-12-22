"""`agentflow orchestrator-persona`: one scheduled leased read over
`agentflow orchestrator-digest`."""

from ._shared import load_settings

NAME = "orchestrator-persona"


def add_parser(sub) -> None:
    p = sub.add_parser(
        "orchestrator-persona",
        help="one leased read of orchestrator-digest per [collective] "
             "orchestrator_minutes (default 60): a quiet read costs no model; "
             "an Attention read sends one bounded Sonnet pass's lines to "
             "Robert. Read + report only - it never writes queue state")
    p.add_argument("--force", action="store_true",
                   help="ignore the cadence gate (never the lease) and read now")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import orchestrator_persona
    return orchestrator_persona.main(settings, force=args.force)
