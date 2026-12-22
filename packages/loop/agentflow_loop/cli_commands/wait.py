"""`agentflow wait`: resident - block until a trigger arrives; print its
path."""

import time

from ._shared import load_settings

NAME = "wait"


def add_parser(sub) -> None:
    wt = sub.add_parser("wait", help="resident: block until a trigger arrives; print its path")
    wt.add_argument("seconds", type=int)
    wt.add_argument("--until-change", action="store_true",
                    help="the overseer loop's pacer: wake on the first real change "
                         "(trigger, mail, moved origin/main, dead run, queue) and print "
                         "'changed: <kind> <detail>'; on timeout print 'quiet <s>s'")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    if args.until_change:
        from agentflow_loop import waiting
        hit = waiting.until_change(settings, args.seconds)
        if hit is None:
            print(f"quiet {args.seconds}s")
            return 1
        print(f"changed: {hit[0]} {hit[1]}".rstrip())
        return 0
    from agentflow_loop import inbox
    deadline = time.monotonic() + args.seconds
    while time.monotonic() < deadline:
        pending = inbox.fresh_pending(settings.inbox)
        if pending:
            print(pending[0])
            return 0
        time.sleep(5)
    return 1
