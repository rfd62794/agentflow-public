"""`agentflow dead-agents`: detect and reap dead sub-agents."""

from ._shared import load_settings

NAME = "dead-agents"


def add_parser(sub) -> None:
    da = sub.add_parser("dead-agents", help="detect dead sub-agents: dead dispatch pids "
                        "still In progress, reused-pid ghost records, orphan processes "
                        "(queue status moved on, pid lingers), stale agent leases. "
                        "--apply reaps leases and kills proven orphans")
    da.add_argument("--apply", action="store_true",
                    help="reap stale leases and kill orphan (tier A) processes; "
                         "without it the sweep only reports")
    da.add_argument("--if-older-than", type=int, metavar="MIN", default=None,
                    help="skip when the newest audit line is younger than MIN "
                         "minutes, so stacked beats do not stack sweeps")
    da.add_argument("--json", action="store_true")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import dead_agents, dead_agents_age
    if args.if_older_than is not None:
        last = dead_agents_age.last_sweep(settings.state_dir)
        mins = dead_agents_age._age_minutes(last) if last else None
        if mins is not None and mins < args.if_older_than:
            print(f"dead-agents: skipped, last sweep {int(mins)}m ago")
            return 0
    out = dead_agents.sweep(settings, apply=args.apply,
                            source="beat" if args.if_older_than is not None else "manual")
    if args.json:
        import json as _json
        print(_json.dumps(out, default=str))
        return 0
    verb = "reaped" if args.apply else "would reap"
    print(f"dead-agents: {len(out['dead_in_progress'])} dead In-progress, "
          f"{len(out['ghosts'])} ghost records, {len(out['orphans'])} orphans "
          f"({len(out['killed'])} killed), {out['stale_leases']} stale leases "
          f"({out['leases_dropped']} {verb}), {out.get('stale_employees', 0)} stale employees "
          f"({out.get('employees_dropped', 0)} {verb}), {out['live_ok']} live ok, "
          f"{len(out['stalled_or_pressure'])} reported, "
          f"{out['superseded']} superseded, "
          f"{len(out['errors'])} errors")
    for key in ("dead_in_progress", "ghosts", "orphans", "killed",
                "stalled_or_pressure", "errors"):
        for line in out.get(key) or []:
            print(f"  {line}")
    return 0
