"""`agentflow free ...`: the native free lane's surface (Smart Inventory §3.1, §3.5).

    agentflow free inventory            the stored provider model snapshot
    agentflow free inventory --refresh  re-fetch every provider's list now
    agentflow free status               today's used/limit per provider and kind
    agentflow free ramp                 the per-workload promotion table
    agentflow free outcome <w> <id> <verdict>   rate one prediction (manual-label
                                        workloads: eval-digest, mail-draft)
    agentflow free outcomes [--json]    the prediction/outcome report: resolved,
                                        unresolved and why
    agentflow free limits               the learned per-model output cap, timeout and
                                        pacing (exit 1 when nothing is learned yet)
    agentflow free shadow <kind> [--days N] [--limit N] [--json]
                                        replay last week's labelled inputs
                                        through the lane (shadow rows only)
    agentflow free bench --models provider:model,... --task <name>
                                        run one task against forced models and
                                        write the scored cost report
    agentflow free reverdict --base <sha> --head <sha> --finding "..." | --findings <file>
                                        did the delta fix finding X - one call, the
                                        structured verdict (exit 0 only when all fixed)

Provider keys are used for the fetches and never printed, logged or written.
"""

from __future__ import annotations


def _inventory(settings, refresh: bool) -> int:
    from agentflow_free import inventory
    lane = getattr(settings, "free", None) or {}
    if refresh:
        if not lane.get("providers"):
            print("no providers configured ([free] providers in agentflow.toml)")
            return 2
        from agentflow_loop import doctor
        doc = inventory.refresh(lane, settings.state_dir, settings=settings,
                                read_secret=doctor.read_secret)
        print(f"refreshed -> {settings.state_dir / 'free' / 'inventory.json'}")
    else:
        doc = inventory.load(settings.state_dir)
        if doc is None:
            print("no inventory yet - run `agentflow free inventory --refresh`")
            return 1
    for err in doc.get("errors") or []:
        print(f"  ! {err}")
    for name in sorted(doc.get("providers") or {}):
        entry = doc["providers"][name]
        models = entry.get("models") or []
        free_n = sum(1 for m in models if m.get("free"))
        lim = entry.get("limits") or {}
        head = f"{name}: {len(models)} chat models, {free_n} free"
        if lim.get("requests_per_day"):
            head += f"; daily cap {lim['requests_per_day']}"
            if lim.get("remaining") is not None:
                head += f" ({lim['remaining']} left)"
            head += f" [{lim.get('source', 'learned')}]"
        print(head)
        picks = entry.get("picks") or {}
        for kind, slug in picks.items():
            if slug:
                print(f"    {kind:<10} -> {slug}")
    fetched = doc.get("fetched_at")
    if fetched:
        print(f"fetched_at {fetched}")
    return 0


def main(settings, args) -> int:
    if args.free_cmd == "inventory":
        return _inventory(settings, getattr(args, "refresh", False))
    if args.free_cmd == "status":
        from agentflow_free import status
        print(status.text(settings))
        try:
            from agentflow_loop import free_ramp
            for line in free_ramp.status_trailer(settings):
                print(line)
        except Exception:                               # noqa: BLE001
            pass
        return 0
    if args.free_cmd == "ramp":
        from agentflow_loop import free_ramp
        print(free_ramp.ramp_text(settings))
        return 0
    if args.free_cmd == "outcome":
        from agentflow_loop import free_ramp
        return free_ramp.outcome_main(settings, args)
    if args.free_cmd == "outcomes":
        from agentflow_loop import free_outcomes_report
        return free_outcomes_report.report_main(settings, args)
    if args.free_cmd == "limits":
        from agentflow_loop import free_limits_doctor
        return free_limits_doctor.limits_main(settings, args)
    if args.free_cmd == "shadow":
        from agentflow_loop import free_shadow_replay
        return free_shadow_replay.main(settings, args)
    if args.free_cmd == "bench":
        from agentflow_free import bench
        from agentflow_loop import doctor
        return bench.main(settings, args, read_secret=doctor.read_secret)
    if args.free_cmd == "reverdict":
        from agentflow_loop import reverdict_free
        return reverdict_free.cli_main(settings, args)
    return 2
