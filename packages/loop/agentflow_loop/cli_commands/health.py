"""`agentflow health`: is everything up, and what needs you - one screen;
exit 1 when anything needs you or an install/overseer is down or stale."""

from ._shared import load_settings

NAME = "health"


def add_parser(sub) -> None:
    h = sub.add_parser("health", help="is everything up, and what needs you - "
                       "one screen; exit 1 when anything needs you or an "
                       "install/overseer is down or stale")
    h.add_argument("--json", action="store_true",
                   help="print the collected document as stable JSON")
    h.add_argument("--quick", action="store_true",
                   help="skip the network reads (the budget section)")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import health, health_render
    doc = health.collect(settings, quick=bool(args.quick))
    print(health_render.render_json(doc) if args.json
          else health_render.render(doc))
    return health.exit_code(doc)
