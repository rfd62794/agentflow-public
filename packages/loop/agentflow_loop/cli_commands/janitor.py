"""`agentflow janitor`: deterministic reap of proven-dead mess."""

from ._shared import load_settings

NAME = "janitor"


def add_parser(sub) -> None:
    from agentflow_loop import janitor
    ja = sub.add_parser("janitor", help="deterministic reap of proven-dead mess: verify temp dirs, "
                                        "orphan test processes (report-only), session worktrees")
    ja.add_argument("--dry-run", action="store_true", help="say what would be reaped; touch nothing")
    ja.add_argument("--apply", action="store_true",
                    help="reap for real, still under the [janitor] gates")
    ja.add_argument("--kind", choices=janitor.KINDS + janitor.NOT_YET_BUILT, default=None,
                    help="run just this kind (default: every built kind)")
    ja.add_argument("--report", action="store_true",
                    help="summarise the last recorded pass; runs nothing")
    ja.add_argument("--readiness", action="store_true",
                    help="build the read-only per-kind readiness report")
    ja.add_argument("--budget-s", type=float, default=None,
                    help="cap a preview at this many seconds (--readiness per kind, "
                         "or a --dry-run preview)")
    ja.add_argument("--json", action="store_true")
    ja.add_argument("--full", action="store_true",
                    help="run the old unbounded --dry-run preview")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    if getattr(args, "readiness", False):
        from agentflow_loop import janitor_readiness
        return janitor_readiness.cli(settings, apply=args.apply,
                                     budget_s=args.budget_s, json_out=args.json,
                                     kind=getattr(args, "kind", None),
                                     dry_run=bool(getattr(args, "dry_run", False)),
                                     full=bool(getattr(args, "full", False)),
                                     report=bool(getattr(args, "report", False)))
    if getattr(args, "report", False):
        from agentflow_loop import janitor_worktrees
        import json as _json
        summary = janitor_worktrees.last_pass_summary(settings.state_dir)
        if args.json:
            print(_json.dumps(summary, default=str))
        else:
            cfg = getattr(settings, "janitor", None) or {}
            cfg = cfg if isinstance(cfg, dict) else {}
            print(janitor_worktrees.report_text(settings.state_dir, cfg))
        return 0
    from agentflow_loop import janitor
    from datetime import datetime, timezone
    kinds = {args.kind} if args.kind else None
    # --kind done_worktrees previews by default (its table is the review surface);
    # --apply reaps for real, --dry-run always wins over both.
    dry_run = True if (args.dry_run or (kinds == {"done_worktrees"} and not args.apply)) \
        else (False if args.apply else None)
    budget_s = getattr(args, "budget_s", None)
    full = bool(getattr(args, "full", False))
    cfg = getattr(settings, "janitor", None) or {}
    cfg = cfg if isinstance(cfg, dict) else {}
    effective_budget = budget_s if budget_s is not None else cfg.get("preview_budget_s", 120)
    try:
        unlimited = float(effective_budget) == 0.0
    except (TypeError, ValueError):
        unlimited = False
    if dry_run is True and unlimited and not full:
        import sys
        print("janitor: --budget-s 0 is unlimited; pass --full to confirm", file=sys.stderr)
        return 2
    if dry_run is True and full and not args.json:
        from agentflow_loop import janitor_worktrees
        summary = janitor_worktrees.last_pass_summary(settings.state_dir) or {}
        kind_s = summary.get("kind_s") or {}
        try:
            measured = sum(float(v) for v in kind_s.values())
        except (TypeError, ValueError):
            measured = 0.0
        print(f"janitor: warning: --full is unbounded; last measured full-pass "
              f"seconds {measured:.1f}", flush=True)
    def stream_done(name, counts, secs):
        if not args.json:
            print(f"  {name}: {counts[0]}/{counts[1]}/{counts[2]} in {secs:.1f}s",
                  flush=True)
    out = janitor.janitor_pass(settings, datetime.now(timezone.utc),
                               dry_run=dry_run, kinds=kinds,
                               budget_s=budget_s, preview_full=full,
                               kind_done=stream_done if dry_run is True else None)
    if args.json:
        import json as _json
        print(_json.dumps(out, default=str))
    else:
        print(f"janitor: reaped {len(out.get('reaped', []))}, "
              f"reported {len(out.get('reported', []))}, "
              f"skipped {len(out.get('skipped', []))}, "
              f"errors {len(out.get('errors', []))}, "
              f"deferred {len(out.get('deferred', []))}")
        for line in (out.get("reaped", []) + out.get("reported", [])
                     + out.get("skipped", []) + out.get("deferred", [])
                     + out.get("errors", [])):
            print(f"  {line}")
        candidates = out.get("candidates") or []
        if candidates:
            print(f"candidates: {len(candidates)}")
            for c in candidates:
                size = "-" if c.get("bytes") is None else str(c["bytes"])
                print(f"  {c['class']:<9} {size:>12} {str(c.get('row') or '-'):<12} "
                      f"{c['path']}  {c['reason']}")
    return 0
