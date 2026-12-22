"""`agentflow steward`: the deterministic steward pass - merge-when-green,
conflict-free resync, judgment tickets, overseer wake on tickets."""

import sys

from ._shared import load_settings

NAME = "steward"


def add_parser(sub) -> None:
    st = sub.add_parser("steward", help="the deterministic steward: scheduled "
                        "merge-when-green, conflict-free resync, judgment "
                        "tickets. `steward run` is dry unless --apply and each "
                        "duty's <duty>_dry_run flag is off")
    verbs = st.add_subparsers(dest="steward_cmd")
    rn = verbs.add_parser("run", help="run one steward pass (default verb)")
    rn.add_argument("--apply", action="store_true",
                    help="let live-flagged duties act; without it every duty "
                         "is an audit that logs 'would merge'/'would resync'")
    rn.add_argument("--repo", default=None,
                    help="sweep only this repo (overrides [steward] repos)")
    rn.add_argument("--json", action="store_true",
                    help="print the pass report as JSON")
    tk = verbs.add_parser("tickets", help="list judgment tickets")
    tk.add_argument("--status", default="open",
                    help="open (default), applied, defaulted, or all")
    tk.add_argument("--json", action="store_true",
                    help="print the tickets as JSON")
    an = verbs.add_parser("answer", help="answer a ticket: "
                          "steward answer <id> --option N --by <name>")
    an.add_argument("id", help="the ticket id")
    an.add_argument("--option", type=int, required=True,
                    help="the option index to choose")
    an.add_argument("--by", default=None,
                    help="who answers (default: the resolved actor)")
    an.add_argument("--note", default="",
                    help="a one-line note on the answer")
    cl = verbs.add_parser("claim", help="claim a ticket: "
                          "steward claim <id> --by <name>")
    cl.add_argument("id", help="the ticket id")
    cl.add_argument("--by", default=None,
                    help="who claims it (default: the resolved actor)")


def _actor() -> str:
    from agentflow_loop import merge_identity
    return merge_identity.resolve_actor()


def dispatch(args) -> int:
    cmd = getattr(args, "steward_cmd", None) or "run"
    if cmd == "tickets":
        return _tickets(args)
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import steward
    if cmd == "run":
        from agentflow_loop import steward_seams
        lock = steward_seams.pass_lock(settings)
        if not lock.try_acquire():
            print("steward: another pass holds the steward lock - skipped")
            return 0
        try:
            return steward.main(args, settings)
        finally:
            lock.release()
    return _ticket_write(args, settings, cmd)


def _tickets(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import steward_tickets
    status = str(getattr(args, "status", "open") or "open")
    if status == "all":
        recs = steward_tickets.all_tickets(settings.state_dir)
    elif status == "open":
        recs = steward_tickets.open_tickets(settings.state_dir)
    else:
        recs = [r for r in steward_tickets.all_tickets(settings.state_dir)
                if r.get("status") == status]
    if getattr(args, "json", False):
        import json
        print(json.dumps(recs, indent=1))
    else:
        print(steward_tickets.render(recs) or f"no {status} tickets")
    return 0


def _ticket_write(args, settings, cmd) -> int:
    from agentflow_loop import steward_tickets
    by = getattr(args, "by", None) or _actor()
    if cmd == "answer":
        rec, err = steward_tickets.answer(
            settings.state_dir, args.id, args.option, by,
            note=getattr(args, "note", ""))
    else:
        rec, err = steward_tickets.claim(settings.state_dir, args.id, by)
    if err:
        print(f"steward: {err}", file=sys.stderr)
        return 1
    print(f"{rec['id']}: {rec['status']} "
          f"({'option ' + str(rec['answer']['option']) if cmd == 'answer' else by})")
    return 0
