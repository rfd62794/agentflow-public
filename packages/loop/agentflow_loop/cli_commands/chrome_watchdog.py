"""`agentflow chrome-watchdog`: the resident Chrome zombie-session watchdog -
kill + relaunch a chrome.exe session that has processes but zero visible
windows. `--once` is the manual detection probe; the task installs through
`agentflow install-task chrome-watchdog`."""

from ._shared import load_settings

NAME = "chrome-watchdog"


def add_parser(sub) -> None:
    p = sub.add_parser("chrome-watchdog",
                       help="watch for a windowless (zombie) Chrome session and restart it")
    p.add_argument("--once", action="store_true",
                   help="one detection pass, print the verdict, exit (the manual test)")
    p.add_argument("--interval", type=float, default=60.0, metavar="S",
                   help="seconds between checks (default 60)")
    p.add_argument("--checks", type=int, default=3, metavar="N",
                   help="consecutive zombie sightings before intervening (default 3)")
    p.add_argument("--kill-only", action="store_true",
                   help="kill the zombie session but leave the relaunch to the user")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import chrome_watchdog
    if args.once:
        chrome_watchdog.once(chrome_watchdog.default_seams())
        return 0
    return chrome_watchdog.serve(settings, interval_s=args.interval,
                                 checks=args.checks,
                                 relaunch=not args.kill_only)
