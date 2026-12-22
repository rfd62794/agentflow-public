"""`agentflow caps`: every cap, band and power mode in force, with what each
held in the window - report only; it changes nothing."""

from ._shared import load_settings

NAME = "caps"


def add_parser(sub) -> None:
    cp = sub.add_parser("caps", help="every cap in force and what it actually held")
    csub = cp.add_subparsers(dest="caps_cmd", required=True)
    cr = csub.add_parser("report", help="the caps table: value, source, holds, "
                                      "median wait, outcome shares, verdict")
    cr.add_argument("--days", type=int, default=30, help="window size (default 30)")
    cr.add_argument("--json", action="store_true")
    cs = csub.add_parser("show", help="one cap's row plus its hold history")
    cs.add_argument("name", help="cap name (e.g. review_pile, power:paused, band:high)")
    cs.add_argument("--days", type=int, default=30, help="window size (default 30)")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import caps_report_live
    if args.caps_cmd == "show":
        return caps_report_live.show(settings, args)
    from agentflow_loop import caps_report
    return caps_report.main(settings, args)
