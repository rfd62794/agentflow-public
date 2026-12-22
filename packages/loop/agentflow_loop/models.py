"""`agentflow models` - the install's model inventory, usage and success rates.

The measuring lives in agentflow_models; this module only knows where an
install keeps things: the snapshot under state_dir/models/, the queue's
runs.jsonl under dispatch_logs/, and the supervisor's records wherever
devin_cli_mcp puts them.
"""

from __future__ import annotations

import sys


def _changes(out_dir) -> int:
    """`models changes`: 0 all clear, 2 no snapshot, 10 something to act on or to distrust - a
    change or ending offer, a stale snapshot, an unreadable earlier one or a bad offers file."""
    from datetime import datetime
    from agentflow_models import changes, inventory
    current = inventory.load_snapshot(out_dir)
    if current is None:
        print("no snapshot - run `agentflow models refresh`", file=sys.stderr)
        return 2
    warnings = []
    stale = inventory.stale_warning(current)
    if stale:
        warnings.append(stale)
    previous = inventory.load_snapshot(out_dir, inventory.PREVIOUS_NAME)
    if previous is None and (out_dir / inventory.PREVIOUS_NAME).exists():
        warnings.append("previous snapshot is unreadable - changes cannot be compared; run `agentflow models refresh`")
    try:
        offers = changes.load_offers()
    except (OSError, ValueError, KeyError, TypeError) as exc:
        offers = []
        warnings.append(f"free offers not checked: {exc}")
    found = changes.diff(previous, current) if previous else []
    ending = changes.notices(current, offers, datetime.now().astimezone())
    print(f"snapshot {current.fetched_at}"
          + (f", compared with {previous.fetched_at}" if previous else ", no earlier snapshot yet"))
    for warning in warnings:
        print(f"warning: {warning}")
    print(changes.render(found, ending))
    # 10: something needs attention, so a watcher can act without reading the text.
    return 10 if ending or found or warnings else 0


def main(settings, args) -> int:
    from agentflow_models import inventory, outcomes, usage

    out_dir = settings.state_dir / "models"
    if args.models_cmd == "refresh":
        try:
            path, catalog = inventory.refresh(out_dir, devin_cli=settings.devin_cli)
        except inventory.RefreshError as exc:
            print(f"models refresh: {exc}", file=sys.stderr)
            return 2
        total = sum(len(f.variants) for f in catalog.families)
        free = sum(1 for v in catalog.variants() if v.free)
        print(f"{path} - {len(catalog.families)} families, "
              f"{total} variants ({free} free)")
        return 0
    if args.models_cmd == "list":
        catalog = inventory.load_snapshot(out_dir)
        if catalog is None:
            print(f"no snapshot at {out_dir / inventory.SNAPSHOT_NAME} - "
                  "run `agentflow models refresh`", file=sys.stderr)
            return 2
        print(inventory.render_list(catalog))
        return 0
    if args.models_cmd == "changes":
        return _changes(out_dir)
    if args.models_cmd == "compat":
        from agentflow_agents import runner as agents_runner
        from agentflow_models import compat, registry
        specs = [args.model] if args.model else registry.load().names()
        calls = {}

        def call_model(spec, prompt):
            # The production seam: runner.spec_call is `claude -p` with the
            # same env handling and no tool grants the specialist lanes use.
            # A free-pool spec's prompt never crosses client.ask - spec_call
            # applies the secrets scrub at that sink, so this call site needs
            # no pass of its own.
            if spec not in calls:
                calls[spec] = agents_runner.spec_call(
                    settings, spec, timeout_s=args.timeout * 60)
            return calls[spec](prompt)

        doc = compat.run(settings.state_dir, call_model=call_model, models=specs,
                         timeout_seconds=args.timeout * 60)
        print(compat.summary_text(doc))
        print(f"full results: {compat.results_file(settings.state_dir)}")
        return 0
    if args.models_cmd == "report":
        from agentflow_loop import model_probe
        runs_file = settings.dispatch_logs / "runs.jsonl"
        print(outcomes.report_text(usage.per_model(), outcomes.per_model(runs_file)))
        print()
        print(model_probe.probes_text(model_probe.read(out_dir / model_probe.PROBES_FILE)))
        try:
            from agentflow_free import budget as free_budget
            credit = free_budget.status_line(settings, refresh=True)
        except Exception:                                    # noqa: BLE001
            credit = None
        if credit:
            print(credit)
        return 0
    return 1
