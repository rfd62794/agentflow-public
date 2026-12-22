"""`agentflow budget`: what each agent has spent, what is left, and when it
comes back."""

import sys

from ._shared import load_settings

NAME = "budget"


def add_parser(sub) -> None:
    bdg = sub.add_parser("budget", help="what each agent has spent, what is left, and when it comes back")
    bdg.add_argument("words", nargs="*",
                     help="'sessions [24h|7d]' lists Claude sessions by spend; "
                          "'tree [24h|7d]' agent -> children -> sources; "
                          "'directives [<slug>|<Repo:File.md>]' cost per work item; "
                          "'remaining' budget - accrued per configured actor; "
                          "'types' the agent-type scorecard (runs, retries, first pass, est. $/merge); "
                          "'allowance' how many sonnet/haiku subagents right now (spec phase 1); "
                          "'clear-observed' drop a self-calibration record from state.json; "
                          "'devin' live quota %%, overage $, session tokens and context fill; "
                          "'context' context tokens per session from the transcripts")
    bdg.add_argument("--json", action="store_true",
                     help="allowance: print {sonnet, haiku, max_depth, reason} as JSON; "
                          "context: print the session rows as JSON")
    bdg.add_argument("--session", default=None, metavar="ID",
                     help="context: only the named session")
    bdg.add_argument("--smart", action="store_true",
                     help="context: the ledger-derived ceilings per (model, step kind)")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import spend
    if args.words and args.words[0] == "sessions":
        span = args.words[1] if len(args.words) > 1 else "24h"
        if span not in ("24h", "7d"):
            print("usage: agentflow budget sessions [24h|7d]", file=sys.stderr)
            return 2
        print(spend.sessions_text(settings, span))
        return 0
    if args.words and args.words[0] == "tree":
        span = args.words[1] if len(args.words) > 1 else "24h"
        if span not in ("24h", "7d"):
            print("usage: agentflow budget tree [24h|7d]", file=sys.stderr)
            return 2
        print(spend.tree_text(settings, span))
        return 0
    if args.words and args.words[0] == "directives":
        print(spend.directives_text(settings, args.words[1] if len(args.words) > 1 else None))
        return 0
    if args.words and args.words[0] == "remaining":
        print(spend.remaining_text(settings))
        return 0
    if args.words and args.words[0] == "types":
        print(spend.types_text(settings))
        return 0
    if args.words and args.words[0] == "clear-observed":
        print(spend.clear_observed(settings))
        return 0
    if args.words and args.words[0] == "devin":
        if len(args.words) > 1:
            print("usage: agentflow budget devin", file=sys.stderr)
            return 2
        from agentflow_loop import devin_meter
        print(devin_meter.text(settings))
        return 0
    if args.words and args.words[0] == "allowance":
        import json as _json
        from datetime import datetime
        from agentflow_budget import allowance as allowance_mod, leases as leases_mod
        from agentflow_loop import resources
        now = datetime.now().astimezone()
        state = leases_mod.read(settings.agent_leases_file, now)
        running = leases_mod.counts(state["leases"])
        a = allowance_mod.compute(spend.current(settings), running,
                                  resources.free_ram_gb(), settings)
        if args.json:
            print(_json.dumps(a.to_dict()))
        else:
            print(f"sonnet {a.sonnet}, haiku {a.haiku}, max depth {a.max_depth} - {a.reason}")
        return 0
    if args.words and args.words[0] == "context":
        # `agentflow budget context [--session <id>] [--smart] [--json]` (3.1):
        # the context ledger - real per-turn context cost from the transcripts.
        if len(args.words) > 1:
            print("usage: agentflow budget context [--session <id>] [--smart] "
                  "[--json]", file=sys.stderr)
            return 2
        print(spend.context_text(settings, session=args.session,
                                 smart=args.smart, as_json=args.json))
        return 0
    if args.words:
        print("usage: agentflow budget [sessions [24h|7d] | tree [24h|7d] | "
              "directives [<slug>|<Repo:File.md>] | remaining | types | clear-observed | "
              "devin | allowance | context [--session <id>] [--smart] [--json]]",
              file=sys.stderr)
        return 2
    print(spend.text(settings))
    return 0
