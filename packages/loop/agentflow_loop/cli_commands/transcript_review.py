"""`agentflow transcript-review`: the weekly transcript review's command side
(eval framework phase 5). Prints up to 5 failed dispatch attempts from the
lookback window as redacted text blocks for a [specialists.jobs] entry to hand
to the specialist - or exactly NO_CANDIDATES when the window held no failures.
Refuses without [free] judge_egress = true, the same opt-in `eval judge`
needs: transcript text leaves the machine."""

NAME = "transcript-review"


def add_parser(sub) -> None:
    tr = sub.add_parser("transcript-review", help="eval phase 5 weekly transcript review: "
                        "the specialists job's command - up to 5 failed attempts sampled "
                        "from the lookback window (stratified by cause, seeded by the "
                        "week) printed as redacted blocks, or NO_CANDIDATES; needs "
                        "[free] judge_egress = true")
    tr.add_argument("--days", type=int, default=None,
                    help="lookback window in days (default 7)")
    tr.add_argument("--k", type=int, default=None,
                    help="failures to sample (default 5)")
    tr.add_argument("--seed", default=None,
                    help="sample seed (default: the ISO week, so a re-run inside the "
                         "same week names the same failures)")


def dispatch(args) -> int:
    from agentflow_loop import transcript_review
    return transcript_review.main(args)
