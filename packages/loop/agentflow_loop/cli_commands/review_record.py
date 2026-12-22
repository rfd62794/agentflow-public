"""`agentflow review-record`: store an independent reviewer's verdict for a PR
head, the review half of the merge gate (docs/COLLABORATION.md section 3c)."""

from ._shared import load_settings

NAME = "review-record"


def add_parser(sub) -> None:
    rr = sub.add_parser(
        "review-record",
        help="record an independent reviewer's verdict for a PR at its current head "
             "(the review half of the merge gate); refused for dispatched runs")
    rr.add_argument("repo", help="repo name under the workspace (or a checkout path)")
    rr.add_argument("pr", type=int, help="PR number")
    rr.add_argument("--head", required=True, help="the full head sha that was reviewed")
    rr.add_argument("--verdict", required=True,
                    help="MERGE, MERGE_WITH_NITS or CHANGES-NEEDED")
    rr.add_argument("--reviewer", required=True,
                    help="who reviewed, e.g. subagent-sonnet - never the builder")
    rr.add_argument("--remote", default=None,
                    help="restrict PR resolution to this remote's fork")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import merge_identity, merge_review, safe_merge
    repo_root = safe_merge.resolve_repo(args.repo)
    if repo_root is None:
        print(f"review-record: no repo {args.repo!r} under the workspace")
        return 2
    ok, message = merge_review.record(
        settings, repo_root, args.pr, head=args.head, verdict=args.verdict,
        reviewer=args.reviewer, actor=merge_identity.resolve_actor(),
        only_remote=args.remote)
    print(f"review-record: {message}")
    return 0 if ok else 3
