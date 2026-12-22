"""`agentflow handoff`: commit + push this install's in-progress AgentFlow
work, then Block it for the peer install to take over."""

from ._shared import load_settings

NAME = "handoff"


def add_parser(sub) -> None:
    hf = sub.add_parser("handoff", help="commit + push this install's in-progress AgentFlow work, "
                                        "then Block it for the peer install to take over")
    hf.add_argument("--stop", action="store_true",
                    help="also end the runs' processes (default: leave them)")
    hf.add_argument("--resume-brief", action="store_true",
                    help="write a capped resume brief for THIS session from the context "
                         "ledger, then exit (no commit/push; 3.4)")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import handoff
    if args.resume_brief:
        # Refresh the ledger first so the brief describes this session, not
        # a stale one; the brief stays under the hard cap (3.4).
        import os
        from agentflow_loop import spend
        spend.refresh(settings)
        path = handoff.resume_brief(settings, os.getcwd())
        if path is None:
            print("no context record for this session yet - nothing to brief")
            return 1
        print(f"resume brief -> {path}")
        return 0
    result = handoff.handoff(settings, stop=args.stop)
    print("\n".join(result["lines"]))
    return 1 if result["errors"] else 0
