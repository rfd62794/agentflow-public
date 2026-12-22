"""`agentflow beat-report`: the overseer pane's five-line status."""

from ._shared import load_settings

NAME = "beat-report"


def add_parser(sub) -> None:
    sub.add_parser("beat-report", help="the overseer pane's five-line status: mail, "
                                       "remotes, runs, queue, what waits on Robert")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import beat_report
    rc = beat_report.main(settings)
    try:                                     # the ledger hook, fail-silent
        from agentflow_loop import beat_ledger
        beat_ledger.record(settings.state_dir, "other", source="beat-report",
                           model_turn=False,
                           cfg=getattr(settings, "beat_ledger", None))
    except Exception:                                                    # noqa: BLE001
        pass
    return rc
