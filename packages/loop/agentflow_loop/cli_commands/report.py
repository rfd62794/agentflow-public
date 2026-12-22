"""`agentflow report`: the daily harness report - daily | cost."""

from ._shared import load_settings

NAME = "report"


def add_parser(sub) -> None:
    rp = sub.add_parser("report", help="the daily harness report: file, brief line and mail")
    rpsub = rp.add_subparsers(dest="report_cmd", required=True)
    rpd = rpsub.add_parser("daily", help="write docs/reports/daily/<today>.md and notify; "
                                       "idempotent per day")
    rpd.add_argument("--force", action="store_true", help="regenerate an already-written day")
    rpc = rpsub.add_parser("cost", help="per-directive dispatch cost: runs, wall minutes by "
                                        "agent, requeues, supervision touches, tagged "
                                        "subagents and outcome, plus totals - is dispatch "
                                        "worth it (docs/notes/2026-09-26-dispatch-benchmark-7d.md)")
    rpc.add_argument("--days", type=int, default=7, help="window size (default 7)")
    rpc.add_argument("--repo", default=None, help="only this repo (default: every repo)")
    rpc.add_argument("--json", action="store_true")
    rpk = rpsub.add_parser("check", help="deterministic evidence check on a helper "
                                       "report: every claim needs a command that can "
                                       "prove it, and a sha that resolves on its branch")
    rpk.add_argument("path", help="report file to check, or - for stdin")
    rpk.add_argument("--json", action="store_true")
    rpn = rpsub.add_parser("overnight", help="the three overnight numbers per night, "
                                             "newest first - prep minutes (proxy), "
                                             "in-window blocks with top death "
                                             "signatures, morning acceptance - plus "
                                             "the 7-night trend (the freeze's exit test)")
    from agentflow_loop.cli_commands import report_overnight
    report_overnight.add_arguments(rpn)
    rpcd = rpsub.add_parser("cadence", help="the cadence experiment's daily line of "
                                            "five numbers beside the frozen baseline, "
                                            "and the spec s.3 verdict "
                                            "(docs/superpowers/specs/"
                                            "2026-10-11-cadence-experiment.md)")
    from agentflow_loop.cli_commands import report_cadence
    report_cadence.add_arguments(rpcd)
    rpi = rpsub.add_parser("improvement", help="before/after over two fixed, "
                                             "non-overlapping windows, per install "
                                             "and fleet: reached-Review, refused "
                                             "share, judging reach, merged PRs/day, "
                                             "main-red, review pile, readiness")
    from agentflow_loop.cli_commands import report_improvement
    report_improvement.add_arguments(rpi)


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    if args.report_cmd == "cost":
        from agentflow_loop import cost_report
        return cost_report.main(settings, args)
    if args.report_cmd == "check":
        from agentflow_loop import report_check
        return report_check.main(args, workspace=settings.workspace)
    if args.report_cmd == "overnight":
        from agentflow_loop.cli_commands import report_overnight
        return report_overnight.main(settings, args)
    if args.report_cmd == "cadence":
        from agentflow_loop.cli_commands import report_cadence
        return report_cadence.main(settings, args)
    if args.report_cmd == "improvement":
        from agentflow_loop.cli_commands import report_improvement
        return report_improvement.main(settings, args)
    from agentflow_loop import daily_report
    return daily_report.main(settings, args)
