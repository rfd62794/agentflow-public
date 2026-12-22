"""`agentflow mail-eval`: grade the `agentflow/1` mail router - `golden` on the
frozen case set, `live` read-only on a hub store (Mailbox_Evals_Directive)."""

from ._shared import load_settings

NAME = "mail-eval"


def add_parser(sub) -> None:
    p = sub.add_parser(
        "mail-eval", help="grade the agentflow/1 mail router: `golden` on the "
                          "frozen case set, `live` (read-only) on a hub store")
    sp = p.add_subparsers(dest="mail_eval_cmd", required=True)
    g = sp.add_parser("golden", help="grade docs/evals/role_cases/mail-route; "
                                     "exit 1 on any hard-gate or baseline failure")
    g.add_argument("--cases", default=None, help="cases.jsonl or its directory")
    g.add_argument("--baseline", default=None, help="baseline.json override")
    g.add_argument("--write-baseline", action="store_true",
                   help="an accepted run refreshes docs/evals/mail/baseline.json")
    lv = sp.add_parser("live", help="route the newest overseer-inbound mail in a "
                                    "hub store file; a report, always exit 0")
    lv.add_argument("store", nargs="?", default=None,
                    help="hub store JSONL (default [mailbox] store)")
    lv.add_argument("--state-dir", default=None,
                    help="evals/mail-live.jsonl's parent (default state_dir)")


def dispatch(args) -> int:
    if args.mail_eval_cmd == "golden":
        from agentflow_loop import mail_eval
        return mail_eval.run_golden(args.cases, args.baseline,
                                    write_baseline=args.write_baseline)
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import mail_eval_live
    return mail_eval_live.main(settings, args)
