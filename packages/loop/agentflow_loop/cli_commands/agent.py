"""`agentflow agent`: the explicit form of the catalog-driven agent front door."""

from ._shared import load_settings

NAME = "agent"


def add_parser(sub) -> None:
    p = sub.add_parser("agent", help="the catalog-driven agent front door: launch one "
                                     "provider kind, or refresh an employee heartbeat")
    subp = p.add_subparsers(dest="agent_cmd", required=True)
    launch = subp.add_parser("launch", help="ensure the deterministic core, then launch "
                                            "a provider kind from the catalog")
    launch.add_argument("name", help="a front-door catalog entry, e.g. devin or claude")
    hb = subp.add_parser("heartbeat", help="refresh one employee lease heartbeat")
    hb.add_argument("--file", required=True, help="the employee lease path")


def dispatch(args) -> int:
    if args.agent_cmd == "heartbeat":
        from agentflow_loop import front_door
        return front_door.heartbeat(args.file)
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import front_door
    outcome = front_door.launch_employee(settings, args.name)
    print(outcome.message)
    return 0 if outcome.ok else 1
