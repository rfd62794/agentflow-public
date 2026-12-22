"""`agentflow cloud`: a cloud container's own lifecycle (rejoin) and the
cloud-agents lane's kill switch and status (status|off|on)."""

NAME = "cloud"


def add_parser(sub) -> None:
    cl = sub.add_parser("cloud", help="a fresh cloud container's way back: rejoin runs the "
                                      "handoff's rejoin steps (config, keys, tailnet, "
                                      "sealed notes, mail) idempotently; status|off|on "
                                      "are the cloud-agents lane's status and kill switch, "
                                      "poll is its one-beat session watcher")
    cl.add_argument("cloud_cmd", choices=("rejoin", "status", "off", "on",
                                          "poll"))
    cl.add_argument("--dry-run", action="store_true", help="print the plan; change nothing")
    cl.add_argument("--no-mail", action="store_true",
                    help="rejoin: do not read mail (an unattended boot must not consume "
                         "the overseer's unread cursor)")
    cl.add_argument("--install", default=None,
                    help="install name for a first write of agentflow.toml (default "
                         "claude-cloud; an existing toml's [install] name wins)")


def _status(settings) -> int:
    from agentflow_loop.cloud_agents import holds, lane, pulse_line
    from agentflow_loop.cloud_agents.settings import load
    cfg = load(settings)
    seams = lane.default_seams(settings)
    print(pulse_line.line(settings, seams=seams))
    for provider in ("devin", "claude"):
        verdict = lane.evaluate(provider, cfg, seams)
        if verdict.allow:
            # Cloud_Status_Streak_Clear: a read-only allow ends a hold-only
            # streak; refused launches stay on the line until one launches.
            holds.clear_holds(settings, provider)
            print(f"{provider}: allow" + (" (dry-run)" if verdict.dry_run else "")
                  + holds.suffix(settings, provider))
            refused = [r for r in holds.open_rows(settings, provider)
                       if r.get("verdict") == "refused"]
            if refused:
                print(f"  last refused: {refused[-1].get('reason', '')}")
        else:
            # Cloud_Status_Hold_Counter: the verdict is kept, and the line
            # says how long the lane has been saying no.
            holds.record(settings, provider, "hold", "; ".join(verdict.reasons))
            print(f"{provider}: hold" + holds.suffix(settings, provider))
            for reason in verdict.reasons:
                print(f"  {reason}")
    return 0


def _switch(settings, on: bool) -> int:
    from agentflow_loop.cloud_agents.settings import kill_path
    path = kill_path(settings)
    if on:
        path.unlink(missing_ok=True)
        print(f"cloud agents on (kill file removed: {path})")
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        print(f"cloud agents off (kill file present: {path})")
    return 0


def dispatch(args) -> int:
    # rejoin is settings-free on purpose: the whole point of rejoin is that
    # agentflow.toml may not exist yet, so the step runs config.load() itself
    # when the file is there.
    if args.cloud_cmd == "rejoin":
        from agentflow_loop import cloud_rejoin
        return cloud_rejoin.main(args)
    from ._shared import load_settings
    settings = load_settings()
    if settings is None:
        return 2
    if args.cloud_cmd == "status":
        return _status(settings)
    if args.cloud_cmd == "poll":
        from agentflow_loop.cloud_agents import session_watch
        return session_watch.run(
            settings, dry_run=bool(getattr(args, "dry_run", False)))
    return _switch(settings, on=args.cloud_cmd == "on")
