"""`agentflow verify`: merge a branch onto the base in a throwaway worktree,
run the suite, print the safe-merge line or why not."""

NAME = "verify"


def add_parser(sub) -> None:
    vf = sub.add_parser("verify", help="merge a branch onto the base in a throwaway worktree, run the "
                                       "full suite + integrity check, print the safe-merge line or why not")
    vf.add_argument("branch", help="the branch to verify, as named on the remote - "
                                   "or 'request' to file a shared verify request "
                                   "(docs/VERIFY.md), 'cloud' for the cloud "
                                   "peer's stop flag and status, 'lanes' for "
                                   "the read-only router / fast-lane status, or "
                                   "'calibrate' to (re)prove -n for --repo, or "
                                   "'merge-shards' to merge shard records "
                                   "(docs/standards/test-sharding.md)")
    vf.add_argument("extra", nargs="*", help="request only: <repo> <branch>@<sha>; "
                                             "cloud only: status|stop|resume, or "
                                             "vm-up|vm-status|vm-stop-if-idle|"
                                             "vm-ensure-for-queue for the verify VM "
                                             "on demand")
    vf.add_argument("--pr", type=int, default=None,
                    help="request only: post the result tail as a comment on this PR")
    vf.add_argument("--min-free-ram", type=float, default=None, metavar="GB",
                    help="request only: stamp this free-RAM floor instead of the "
                         "(repo, tier)'s last measured footprint or the tier default")
    vf.add_argument("--cloud-ok", action="store_true",
                    help="request only: mark the request servable by a "
                         "[verify.cloud] linux peer; the filer's allowlist is "
                         "the gate (docs/VERIFY.md)")
    vf.add_argument("--tier", default="auto",
                    choices=("auto", "full", "targeted", "docs", "skip", "test-only",
                             "scaffold", "patch", "feature"),
                    help="request only: `auto` (default) lets a repo in [verify.router] "
                         "mode auto run the tier the diff earns; `full` forces full; a "
                         "scoped tier is a floor - the lane re-derives eligibility from "
                         "the diff and runs full whenever it does not qualify")
    vf.add_argument("--force-full", action="store_true",
                    help="run (or request) the full suite whatever the diff - "
                         "overrides the router's docs tier in auto mode")
    vf.add_argument("--audit", action="store_true",
                    help="lanes only: summarize the router's shadow records "
                         "(disagreements, HOLD/runtime-md violations)")
    vf.add_argument("--priority", default=None, choices=("normal", "urgent"),
                    help="request only: 'urgent' jumps the queue ahead of "
                         "older normal requests (RAM fit and the heavy gate "
                         "still apply; default normal)")
    vf.add_argument("--base", default="main", help="branch to merge onto (default main)")
    vf.add_argument("--remote", default="origin")
    vf.add_argument("--repo", default=".", help="the checkout to verify from (default: here)")
    vf.add_argument("--suite", default=None, help="the test command (default: the repo's "
                                                  "`git config agentflow.check`, else the full pytest suite)")
    vf.add_argument("--baseline", action="store_true",
                    help="on failures, also run the base alone and mark which failures are new")
    vf.add_argument("--no-cache", action="store_true",
                    help="run the suite even when the result cache has this merged "
                         "tree green; the fresh verdict still writes a record")
    vf.add_argument("--refresh-cache", action="store_true",
                    help="alias for --no-cache: ignore cache reads, still write")
    vf.add_argument("--allow-stale-head", action="store_true",
                    help="verify even when the resolved tip is not the recorded "
                         "PR/queue-row head; the stored report is stamped "
                         "head_mismatch: true so it cannot serve as current-head "
                         "merge evidence")
    vf.add_argument("--config", default=None, help="path to agentflow.toml (default: the "
                                                   "install's own, via AGENTFLOW_CONFIG or "
                                                   "the repo root)")
    vf.add_argument("--json", action="store_true")
    vf.add_argument("--force", action="store_true", help="calibrate only")
    vf.add_argument("--expect-tree", default="", metavar="TREE",
                    help="merge-shards: the git tree oid every shard must have run")
    vf.add_argument("--expect-count", type=int, default=None, metavar="N",
                    help="merge-shards: the expected collected-test count "
                         "(from a collection-only pass)")
    vf.add_argument("--plan", default="", metavar="FILE",
                    help="merge-shards: a plan JSON carrying expected_count "
                         "and/or tree")
    vf.add_argument("--base-record", default="", metavar="FILE",
                    help="merge-shards: the base's merged record; a skip it "
                         "lacks turns the merge RED")
    vf.add_argument("--out", default="", metavar="FILE",
                    help="merge-shards: write the merged record here "
                         "(default: merged-shards.json beside the first record)")


def calibrate_main(args) -> int:
    """`agentflow verify calibrate --repo <dir> [--force]` - prove (or
    re-prove) ` -p xdist -n N` for one repo and write its record."""
    import json
    from pathlib import Path
    from agentflow_loop import config, xdist_calibrate_run
    try:
        settings = config.load(args.config) if getattr(args, "config", None) \
            else config.load()
    except Exception as exc:                                             # noqa: BLE001
        print(f"verify calibrate: {exc}")
        return 2
    if settings is None:
        print("verify calibrate: this install has no agentflow.toml")
        return 2
    repo_root = Path(args.repo).resolve()
    try:
        rec = xdist_calibrate_run.calibrate(repo_root, settings.state_dir,
                                            settings, force=args.force)
    except Exception as exc:                                             # noqa: BLE001
        print(f"verify calibrate: {exc}")
        return 1
    if getattr(args, "json", False):
        print(json.dumps(rec, indent=2, sort_keys=True))
    else:
        status = "enabled" if rec.get("enabled") else "off"
        print(f"xdist calibration {repo_root.name}: {status} "
              f"({rec.get('reason') or 'no reason'}); serial "
              f"{rec.get('serial_s', 0)}s, parallel "
              f"{rec.get('parallel_s', 0)}s")
    return 1 if rec.get("error") else 0


def merge_shards_main(args) -> int:
    """`agentflow verify merge-shards <records...> --expect-tree <tree>`: ONE
    merged record from N shard records, GREEN (exit 0) only when every rule in
    docs/standards/test-sharding.md holds; RED (exit 3) prints the failing ids."""
    import glob
    import json
    from pathlib import Path
    from directive_queue_mcp import shard_record
    paths = []
    for e in args.extra:
        hit = sorted(glob.glob(e)) if any(c in e for c in "*?[") else [e]
        paths += hit or [e]
    if not paths:
        print("verify merge-shards: give the shard record files")
        return 2
    plan = {}
    if args.plan:
        try:
            plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"verify merge-shards: unreadable plan: {exc}")
            return 2
    tree = args.expect_tree or str(plan.get("tree") or "")
    if not tree:
        print("verify merge-shards: --expect-tree <tree> is required "
              "(or a --plan carrying one)")
        return 2
    count = args.expect_count if args.expect_count is not None \
        else plan.get("expected_count")
    if count is None:
        print("verify merge-shards: --expect-count N or a --plan carrying "
              "expected_count is required (shards agreeing with each other is "
              "not proof that every test ran)")
        return 2
    planned = plan.get("shards")
    base = None
    if args.base_record:
        try:
            base = json.loads(Path(args.base_record).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"verify merge-shards: unreadable base record: {exc}")
            return 2
    recs, problems = shard_record.load_records(paths)
    merged = shard_record.merge(recs, expect_tree=tree, expect_count=count,
                                base=base, problems=problems,
                                expect_shards=int(planned) if planned else None)
    out = Path(args.out) if args.out else Path(paths[0]).with_name("merged-shards.json")
    try:
        shard_record.write_json(out, merged)
    except OSError as exc:
        print(f"verify merge-shards: could not write {out}: {exc}")
        return 2
    print(json.dumps(merged, indent=1) if getattr(args, "json", False)
          else shard_record.render(merged))
    print(f"merged record: {out}")
    return 0 if merged["verdict"] == "GREEN" else 3


def dispatch(args) -> int:
    # Before config.load(): verification needs only a git checkout, so any clone can run it.
    from agentflow_loop import verify, verify_lane
    if args.branch == "request":
        return verify_lane.request_main(args)
    if args.branch == "calibrate":
        return calibrate_main(args)
    if args.branch == "merge-shards":
        return merge_shards_main(args)
    if args.branch == "cloud":
        return verify_lane.cloud_main(args)
    if args.branch == "lanes":
        from agentflow_loop import verify_router_ops
        return verify_router_ops.lanes_main(args)
    # args.suite stays None unless --suite was passed: verify() resolves a
    # configured [verify.recipes.<repo>] first (its timeouts too), then the
    # repo's agentflow.check, then the default suite. Resolving here made
    # agentflow.check outrank the recipe - and pinned every recipe install's
    # CLI verifies to DEFAULT_TIMEOUT_S.
    return verify.main(args)
