"""`agentflow free`: the native free-model lane - inventory | status
(Smart_Inventory §3.1, §3.5)."""

from ._shared import load_settings

NAME = "free"


def add_parser(sub) -> None:
    fp = sub.add_parser("free", help="the native free-model lane: inventory | status "
                                     "(Smart_Inventory §3.1, §3.5)")
    fpsub = fp.add_subparsers(dest="free_cmd", required=True)
    fi = fpsub.add_parser("inventory", help="the provider model snapshot "
                                          "(--refresh re-fetches every provider)")
    fi.add_argument("--refresh", action="store_true")
    fpsub.add_parser("status", help="today's used/limit per provider and task kind")
    fpsub.add_parser("ramp", help="the per-workload promotion table "
                                  "(advisory -> gated -> autonomous)")
    fo = fpsub.add_parser("outcome", help="record a manual verdict for one "
                                          "prediction (`outcomes` prints "
                                          "the report)")
    fo.add_argument("workload")
    fo.add_argument("id")
    fo.add_argument("verdict",
                    choices=("correct", "wrong", "partial", "discarded"))
    fo.add_argument("--note", default="")
    fos = fpsub.add_parser("outcomes", help="the prediction/outcome report: "
                                            "resolved, unresolved and why "
                                            "(`outcome` records a verdict)")
    fos.add_argument("--json", action="store_true",
                     help="print the report as JSON")
    fpsub.add_parser("limits", help="the learned per-model output cap, timeout "
                                    "and pacing (pin one in "
                                    "[free.limits.models.\"<id>\"])")
    fs = fpsub.add_parser("shadow", help="replay last week's labelled inputs "
                                       "through the free lane - shadow rows "
                                       "only, never counted toward live "
                                       "ramp promotion")
    fs.add_argument("kind", choices=("review-triage", "death-class",
                                     "directive-lint"))
    fs.add_argument("--days", type=int, default=7,
                    help="how far back the replay window reaches (default 7)")
    fs.add_argument("--limit", type=int, default=50,
                    help="cap on inputs replayed / free calls made (default 50)")
    fs.add_argument("--json", action="store_true",
                    help="print the replay result as JSON")
    fs.add_argument("--send-transcripts", action="store_true",
                    help="allow replaying transcript/diff text through an "
                         "outside provider (review-triage needs this or "
                         "[free] judge_egress = true)")
    fb = fpsub.add_parser("bench", help="run one task against forced models and "
                                        "write the scored cost report")
    fb.add_argument("--models", required=True,
                    help="comma-separated provider:model specs (the first colon "
                         "splits provider from model)")
    fb.add_argument("--task", required=True,
                    help="task fixture name, resolved under state then shipped fixtures")
    fb.add_argument("--rubric", default=None,
                    help="rubric JSON file (default: the shipped review rubric)")
    fb.add_argument("--max-usd", type=float, default=0.25,
                    help="known-cost ceiling for the whole run (default 0.25)")
    fr = fpsub.add_parser("reverdict", help="re-check review findings against a push "
                                          "delta on the free lane (did the delta fix "
                                          "finding X?) - one call, no retry")
    fr.add_argument("--repo", default=".",
                    help="checkout to take `git diff base..head` from (default: here)")
    fr.add_argument("--base", required=True,
                    help="the head the findings were made against")
    fr.add_argument("--head", required=True,
                    help="the new head to re-check")
    fr.add_argument("--branch", default=None)
    fr.add_argument("--pr", type=int, default=None)
    fr.add_argument("--finding", action="append", default=[],
                    help="one finding, repeatable")
    fr.add_argument("--findings", default=None,
                    help="JSON file: a findings list, or a stored verdict object "
                         "carrying one")
    fr.add_argument("--diff", default=None,
                    help="a pre-computed delta file instead of git diff base..head")
    fr.add_argument("--json", action="store_true")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import free_cli
    return free_cli.main(settings, args)
