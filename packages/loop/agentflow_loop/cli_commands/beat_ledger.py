"""`agentflow beat-ledger`: summary | record - the overseer beat ledger's two
faces (Deterministic_Overseer_P0_Measure). summary prints the windowed
measurement; record is the one-line entry point a model-driven beat uses to
log itself (it has no code path of its own to hook)."""

import json
from datetime import datetime

from ._shared import load_settings

NAME = "beat-ledger"


def add_parser(sub) -> None:
    bl = sub.add_parser("beat-ledger",
                        help="the overseer beat ledger: summary | record. Phase 0 "
                             "measures empty beats and context-per-turn before the "
                             "deterministic-overseer roadmap changes anything.")
    bls = bl.add_subparsers(dest="ledger_cmd", required=True)
    bsum = bls.add_parser("summary", help="beats, empty ratio, model turns and "
                                        "avg context tokens/turn over --days")
    bsum.add_argument("--days", type=int, default=7)
    bsum.add_argument("--json", action="store_true")
    brec = bls.add_parser("record", help="append one ledger line - the overseer prompt's "
                                       "own entry point; always exits 0")
    brec.add_argument("--kind", required=True,
                      help="digest-empty | action | mail | pr | review | other "
                           "(anything else is recorded as other)")
    brec.add_argument("--source", required=True,
                      choices=("beat", "beat-report", "news-hook", "overseer"))
    brec.add_argument("--model-turn", action="store_true",
                      help="set when a model turn ran this beat")
    brec.add_argument("--trigger", default=None, help="short token: new_mail, "
                                                    "dead_run, review_evidence, timer, ...")
    brec.add_argument("--action", default="", help="one line, ids and counts only "
                                                 "- never message text")


def dispatch(args) -> int:
    settings = load_settings()
    if args.ledger_cmd == "record":
        if settings is None:
            return 0                     # always 0 per the directive
        from agentflow_loop import beat_ledger
        beat_ledger.record(settings.state_dir, args.kind, source=args.source,
                           model_turn=args.model_turn, trigger=args.trigger,
                           action=args.action,
                           cfg=getattr(settings, "beat_ledger", None))
        return 0
    if settings is None:
        return 2
    from agentflow_loop import beat_ledger_summary
    records = beat_ledger_summary.read(settings.state_dir)
    s = beat_ledger_summary.summarize(records, days=args.days,
                                    now=datetime.now().astimezone())
    if args.json:
        print(json.dumps(s, default=str, indent=1))
        return 0
    if not records:
        print("beat-ledger: no records yet")
        return 0
    pct = f"{s['empty_ratio'] * 100:.0f}%"
    tok = (f"avg tokens/turn {s['avg_tokens_per_turn']} "
           f"(context size, {s['tokens_available']} records)"
           if s["avg_tokens_per_turn"] is not None
           else "avg tokens/turn unavailable (no token data)")
    top = ", ".join(f"{t} x{n}" for t, n in s["top_triggers"]) or "-"
    print(f"beats {s['beats']}  empty {s['empty']} ({pct})  "
          f"model turns {s['model_turns']}  {tok}  top triggers: {top}")
    return 0
