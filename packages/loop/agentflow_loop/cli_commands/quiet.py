"""`agentflow quiet -- <cmd>`: run a test/build command into a log file and print
one summary line plus a few failing ids."""

NAME = "quiet"


def add_parser(sub) -> None:
    from agentflow_loop import quiet_run
    p = sub.add_parser("quiet",
                       help="run a test or build command with its output in a log "
                            "file; print one RUN summary line and at most 8 failing "
                            "ids (--known FILE splits known-red from new)")
    quiet_run.add_arguments(p)


def dispatch(args) -> int:
    from agentflow_loop import quiet_run
    return quiet_run.run(args)
