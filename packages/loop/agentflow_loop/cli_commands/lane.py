"""`agentflow lane <janitor|verify|runner>`: run one deterministic-core lane in
this process (P1). Started by `core up` when its `[core]` flag is on, restarted
by the supervisor and watchdog - never by itself. `runner` is P2 and not built."""

from ._shared import load_settings

NAME = "lane"
LANE_NAMES = ("janitor", "verify", "runner")
RUNNER_MESSAGE = "runner lane not built yet (P2)"


def add_parser(sub) -> None:
    p = sub.add_parser("lane", help="run one core lane (janitor | verify) on the lane host")
    p.add_argument("name", choices=LANE_NAMES)
    p.add_argument("--once", action="store_true",
                   help="run one pass, then exit (default: loop until stopped)")


def dispatch(args) -> int:
    if args.name == "runner":
        print(RUNNER_MESSAGE)
        return 2
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import core_lane_steps
    host = core_lane_steps.build_host(args.name, settings)
    return host.serve(max_passes=1 if args.once else None)
