"""`agentflow core-watchdog`: the core-invariants watchdog's task entry
(Core_Invariants_Watchdog_Directive WP3). Default prints every finding
read-only (no alerts, no restarts, no state writes); `--serve` runs the alert/
restart loop on `[core] watchdog_interval_s` - process actuation stays opt-in
through `[core] watchdog_kill`."""

from ._shared import load_settings

NAME = "core-watchdog"


def add_parser(sub) -> None:
    p = sub.add_parser("core-watchdog",
                       help="run the six core-invariants checks")
    p.add_argument("--once", action="store_true", default=False,
                   help="print every finding read-only (the default)")
    p.add_argument("--serve", action="store_true",
                   help="run the alert loop on [core] watchdog_interval_s "
                        "(process actuation is opt-in)")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import core_invariants, core_invariants_watchdog
    if args.serve:
        return core_invariants_watchdog.serve(settings)
    failed = False
    for finding in core_invariants.once(settings):
        failed = failed or not finding.ok
        label = "ok   " if finding.ok else ("UNKN " if finding.unknown else "FAIL ")
        print(label + finding.text)
        if finding.fix:
            print(f"     fix: {finding.fix}")
    return 1 if failed else 0
