"""`agentflow verify-lane`: run at most one queued Review branch's agentflow
verify, cached by head sha."""

NAME = "verify-lane"


def add_parser(sub) -> None:
    vl = sub.add_parser("verify-lane", help="run at most one queued Review branch's "
                                            "agentflow verify, cached by head sha")
    vl.add_argument("--dry-run", action="store_true", help="list what would run; run nothing")
    vl.add_argument("--review", action="store_true",
                    help="after the verify pass, run one review_step pass (what the tick's "
                         "detached lane worker asks for when [verify_lane] review is on)")
    vl.add_argument("--fast", action="store_true",
                    help="run one fast-lane pass: a docs-tier request with no heavy "
                         "slot or lease ([verify.fast_lane], docs/VERIFY.md)")
    vl.add_argument("--config", default=None, help="path to agentflow.toml (default: the "
                                                   "install's own, via AGENTFLOW_CONFIG or "
                                                   "the repo root)")


def dispatch(args) -> int:
    # Before config.load(): the lane loads the install's config itself (--config
    # honored) - it reads queue status across a whole install's repos, so unlike
    # verify/merge-ready it genuinely needs settings and is not settings-free.
    if getattr(args, "fast", False):
        from agentflow_loop import verify_fast_lane
        return verify_fast_lane.main(args)
    from agentflow_loop import verify_lane
    rc = verify_lane.main(args)
    if rc or not getattr(args, "review", False) or args.dry_run:
        return rc
    # The tick's detached worker (lane_spawn): the review rides the same process,
    # verify first then review, each under the lane's own lock - never in-tick.
    from agentflow_loop import config, levels, review_step
    from ._shared import _export_for_queue
    settings = config.load(args.config) if args.config else config.load()
    _export_for_queue(settings)
    review_step.run_one(settings, levels._deps(settings))
    return 0
