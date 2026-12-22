"""`agentflow heavy` - the front door for builds and full test suites."""

import argparse
import sys

from ._shared import load_settings

NAME = "heavy"


def add_parser(sub) -> None:
    hp = sub.add_parser("heavy",
                        help="run builds and full test suites through the heavy-start gate")
    verbs = hp.add_subparsers(dest="heavy_cmd", required=True)
    run = verbs.add_parser("run", help="admit, then run <command...>")
    run.add_argument("--need-gb", type=float, default=None, metavar="N",
                     help="free RAM this command needs in GB (never below the mode floor)")
    run.add_argument("--wait-s", type=float, default=1800.0, metavar="S",
                     help="seconds to wait for admission (default 1800)")
    run.add_argument("command", nargs=argparse.REMAINDER,
                     help="-- followed by the command and its arguments")


def dispatch(args) -> int:
    if args.heavy_cmd != "run":
        return 2
    from agentflow_loop import heavy_run
    argv = list(args.command or [])
    if argv and argv[0] == "--":
        argv = argv[1:]
    if not argv:
        print(heavy_run.USAGE, file=sys.stderr)
        return 2
    settings = load_settings()
    if settings is None:
        return 2
    return heavy_run.run(argv, settings, need_gb=args.need_gb,
                         wait_s=args.wait_s)
