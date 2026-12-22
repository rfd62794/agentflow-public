"""`agentflow orchestrator-digest`: one cross-device picture of the swarm."""

from ._shared import load_settings

NAME = "orchestrator-digest"


def add_parser(sub) -> None:
    p = sub.add_parser(
        "orchestrator-digest",
        help="Devices / Ongoing / Remaining / Resolved / Attention across this "
             "install and its peers; NOTHING NEW on a quiet read (exit 0), "
             "exit 2 when anything lands under Attention")
    p.add_argument("--since", metavar="TS",
                   help="ISO timestamp horizon instead of the stored baseline "
                        "(a peek: never writes the state file)")
    p.add_argument("--json", action="store_true",
                   help="print the full model instead of the text digest")
    p.add_argument("--write", action="store_true",
                   help="record this read as the new baseline in "
                        "<state_dir>/orchestrator-digest.json (default is a "
                        "read-only peek)")
    p.add_argument("--ntfy", action="store_true",
                   help="also push this read as one [notify.ntfy] message when "
                        "'digest' is in its send list (never on NOTHING NEW)")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import orchestrator_digest
    return orchestrator_digest.main(settings, since=args.since,
                                    json_output=args.json, write=args.write,
                                    ntfy=args.ntfy)
