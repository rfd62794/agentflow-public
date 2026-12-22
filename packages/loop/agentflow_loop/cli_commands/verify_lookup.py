"""`agentflow verify-lookup <repo> <sha>`: has a suite already run on this exact
commit? One line from the shared verify ledger, before spending a run."""

NAME = "verify-lookup"


def add_parser(sub) -> None:
    from agentflow_loop import verify_lookup
    p = sub.add_parser("verify-lookup",
                       help="one line from the shared verify ledger: GREEN/RED/"
                            "INCONCLUSIVE/MISS for an exact commit - read it before "
                            "running a suite (exit 0 green, 3 red/inconclusive, 2 miss)")
    verify_lookup.add_arguments(p)


def dispatch(args) -> int:
    from agentflow_loop import verify_lookup
    return verify_lookup.run(args)
