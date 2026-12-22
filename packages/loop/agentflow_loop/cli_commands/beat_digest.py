"""`agentflow beat-digest`: deterministic 'what changed' for the overseer beat."""

import os

from ._shared import load_settings

NAME = "beat-digest"


def add_parser(sub) -> None:
    from agentflow_loop import beat_budget, beat_fingerprint
    # The defaults in --help come from Budget itself so the text cannot drift
    # from the values dispatch actually falls back to.
    default = beat_budget.Budget()
    p = sub.add_parser(
        "beat-digest",
        help="one line per new mail/PR/push/review-row/run since the last digest; "
             "prints exactly NOTHING NEW on a quiet beat (exit 0)")
    p.add_argument("--since", metavar="TS",
                   help="ISO timestamp override for the stored 'at' (peek: never "
                        "rewrites stored ids)")
    p.add_argument("--json", action="store_true",
                   help='print {"nothing_new", "sources", "unknown", "timed_out"}')
    p.add_argument("--budget", metavar="SECONDS", type=float, default=None,
                   help=f"total digest time budget (default {default.total_s:g}; "
                        f"0 disables; env {beat_budget.ENV_TOTAL_S})")
    p.add_argument("--source-timeout", metavar="SECONDS", type=float, default=None,
                   help=f"per-source timeout (default {default.per_source_s:g}; "
                        f"env {beat_budget.ENV_SOURCE_S})")
    beat_fingerprint.add_flags(p)
    p.add_argument("--ntfy", action="store_true",
                   help="also push this read as one [notify.ntfy] message when "
                        "'digest' is in its send list (never on NOTHING NEW)")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import beat_budget, beat_digest, beat_fingerprint
    if args.needs_model or args.ack:
        return beat_fingerprint.main(settings, args)
    env = beat_budget.Budget.from_env(os.environ)
    budget = beat_budget.Budget(
        total_s=args.budget if args.budget is not None else env.total_s,
        per_source_s=(args.source_timeout if args.source_timeout is not None
                      else env.per_source_s))
    return beat_digest.main(settings, since=args.since, json_output=args.json,
                            budget=budget, ntfy=args.ntfy)
