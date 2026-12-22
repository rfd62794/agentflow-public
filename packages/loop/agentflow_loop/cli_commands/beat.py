"""`agentflow beat`: the overseer sweep as code."""

import dataclasses
import json

from ._shared import load_settings

NAME = "beat"


def add_parser(sub) -> None:
    bt = sub.add_parser("beat", help="the overseer sweep as code: the flow level plus "
                                     "the death policy and the Review evidence check, "
                                     "emitting needs_judgment[]")
    bt.add_argument("--json", action="store_true",
                    help="print the full {flow, needs_judgment, actions_taken} dict")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import beat
    result = beat.beat(settings)
    try:                                     # the ledger hook: a failure here
        from agentflow_loop import beat_ledger   # must never alter the beat
        needs, actions = result["needs_judgment"], result["actions_taken"]
        if not needs and not actions:
            kind, trigger = "digest-empty", "timer"
        elif actions:
            kind = "action"
            trigger = needs[0].kind if needs else None
        else:
            first = needs[0].kind
            kind = ("mail" if first == "new_mail" or first.startswith("mail")
                    else "review" if first.startswith("review")
                    else "pr" if first.startswith("pr") else "other")
            trigger = first
        beat_ledger.record(settings.state_dir, kind, source="beat",
                           model_turn=False, trigger=trigger,
                           action=f"{len(actions)} actions, {len(needs)} judgments",
                           cfg=getattr(settings, "beat_ledger", None))
    except Exception:                                                    # noqa: BLE001
        pass
    if args.json:
        print(json.dumps(result, indent=1, default=lambda o: dataclasses.asdict(o)
                         if dataclasses.is_dataclass(o) else str(o)))
        return 0
    for j in result["needs_judgment"]:
        print(f"{j.kind}: {j.ref} - {j.reason}")
    for a in result["actions_taken"]:
        print(f"acted {a.get('action')}: {a.get('ref')} - {a.get('outcome')}")
    print(f"needs_judgment: {len(result['needs_judgment'])} "
          f"actions_taken: {len(result['actions_taken'])}")
    return 0
