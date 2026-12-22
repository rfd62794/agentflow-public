"""`agentflow core`: the deterministic core's front door - `up` brings the
supervisor, enabled lanes, runner, watchdog and the chosen deck layout up
idempotently (no model call), `status` prints the one-panel report, `stop`
takes the core down lanes-first. Deterministic-core spec section 2.5."""

from ._shared import load_settings

NAME = "core"


def add_parser(sub) -> None:
    p = sub.add_parser("core", help="the deterministic core: up | status | stop - one "
                                    "command brings the install fully up (deterministic, "
                                    "no model call on the default path)")
    csub = p.add_subparsers(dest="core_cmd", required=True)

    up = csub.add_parser("up", help="ensure the supervisor, enabled lanes, the runner, "
                                    "the watchdog and the layout windows exist, then show "
                                    "the status panel (idempotent)")
    up.add_argument("--layout", metavar="NAME", default=None,
                    help="open the overseer deck in this layout (side-by-side, "
                         "right-stack, left-stack, panes, tabs; [core] layout is "
                         "the default when unset)")
    up.add_argument("--detach", action="store_true",
                    help="ensure the core and return - no windows, no panel "
                         "(the at-startup task's form)")
    up.add_argument("--claude", action="store_true",
                    help="launch the claude overseer client of this install")
    up.add_argument("--devin", action="store_true",
                    help="launch the devin client of this install")
    up.add_argument("--agent", action="append", default=[], metavar="NAME",
                    help="launch a registered CLI agent client (repeatable; combines "
                         "with --claude/--devin)")
    up.add_argument("--once", action="store_true",
                    help="draw one status frame and exit (non-TTY output implies this)")
    up.add_argument("--every", type=float, default=None, metavar="N",
                    help="seconds between status frames (default 5, minimum 1)")

    st = csub.add_parser("status", help="the core status panel: supervisor, lanes, "
                                        "runner jobs, capacity, queue, verify, watchdog, "
                                        "overseers, judgment (read-only)")
    st.add_argument("--json", action="store_true",
                    help="print the status document as JSON instead of the panel")
    st.add_argument("--once", action="store_true",
                    help="draw one frame and exit (non-TTY output implies this)")
    st.add_argument("--every", type=float, default=None, metavar="N",
                    help="seconds between frames (default 5, minimum 1)")

    sp = csub.add_parser("stop", help="stop lanes in reverse start order, then the "
                                     "runner, then the supervisor - graceful first; "
                                     "agents and the watchdog are never touched without "
                                     "--agents / --all")
    sp.add_argument("--lane", metavar="NAME", default=None,
                    help="stop only this lane (janitor, verify, runner)")
    sp.add_argument("--agents", action="store_true",
                    help="also stop live agent processes (they are nobody's children, "
                         "so they are otherwise left running)")
    sp.add_argument("--all", action="store_true",
                    help="also stop the watchdog")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import core_status, core_up
    if args.core_cmd == "up":
        return core_up.up(settings, args)
    if args.core_cmd == "status":
        return core_status.status(settings, args)
    return core_up.stop(settings, args)
