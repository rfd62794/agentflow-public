"""`agentflow reboot plan`: the read-only reboot-readiness verdict (READY, DEFER with
retry_after, or HOLD, each with named reasons). Phase 0 of the Safe_Reboot_And_Recovery
directive: it reports, never acts, and writes nothing. Exit 0 for READY, 1 for DEFER,
2 for HOLD so a script can branch on it."""

import time

from ._shared import load_settings

NAME = "reboot"


def add_parser(sub) -> None:
    p = sub.add_parser("reboot", help="reboot readiness: `plan` prints READY, DEFER "
                                      "(reasons, retry_after) or HOLD; read-only")
    rsub = p.add_subparsers(dest="reboot_cmd", required=True)
    rsub.add_parser("plan", help="print the reboot-readiness verdict (reads only; "
                                 "exit 0 READY, 1 DEFER, 2 HOLD)")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import reboot_readiness as rr
    verdict = rr.evaluate(settings, rr.real_seams(settings), time.time())
    print(rr.render(verdict))
    return {rr.READY: 0, rr.DEFER: 1}.get(verdict.state, 2)
