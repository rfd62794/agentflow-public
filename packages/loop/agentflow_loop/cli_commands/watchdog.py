"""`agentflow watchdog`: the independent watchdog
(Independent_Watchdog_Directive) - the pulse/liveness chain's health read
from OUTSIDE the pulse tree. Bare prints every finding read-only (no ledger,
no alerts, no restarts); `--apply` is the 'AgentFlow Watchdog' scheduled
task's pass: ledger + deduped alerts + the pulse-tree restart pass."""

from ._shared import load_settings

NAME = "watchdog"


def add_parser(sub) -> None:
    p = sub.add_parser("watchdog", help="the independent watchdog: check the "
                                        "pulse/liveness chain from outside "
                                        "the pulse tree")
    p.add_argument("--apply", action="store_true",
                   help="one applying pass: findings ledger + deduped alerts "
                        "+ the pulse-tree restart pass (what the 'AgentFlow "
                        "Watchdog' task fires every few minutes)")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import independent_watchdog
    if args.apply:
        findings = independent_watchdog.apply_once(settings)
    else:
        findings = independent_watchdog.once(settings)
    failed = False
    for finding in findings:
        failed = failed or not finding.ok
        print(("ok   " if finding.ok else "FAIL ") + finding.text)
        if finding.fix:
            print(f"     fix: {finding.fix}")
    return 1 if failed else 0
