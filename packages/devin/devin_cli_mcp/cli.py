"""Human-facing CLI. `watch` is the subcommand dispatch launches detached."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from devin_cli_mcp import dispatch as dispatch_mod
from devin_cli_mcp import reap, runs, watch


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="devin-cli-mcp")
    subs = parser.add_subparsers(dest="command")

    d = subs.add_parser("dispatch", help="preflight, launch and supervise a directive")
    d.add_argument("--repo", required=True)
    d.add_argument("--directive", required=True)
    d.add_argument("--worktree", required=True)
    d.add_argument("--branch")
    d.add_argument("--model")

    w = subs.add_parser("watch", help="supervise an existing run until it finishes")
    w.add_argument("--session", required=True)
    w.add_argument("--directive", required=True)
    w.add_argument("--max-ticks", type=int)

    s = subs.add_parser("status", help="print a run record")
    s.add_argument("--session")
    s.add_argument("--repo")
    s.add_argument("--directive")

    r = subs.add_parser("reap", help="report dead sessions and orphan worktrees")
    r.add_argument("--apply", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])

    if args.command is None:
        parser.print_help()
        return 0

    if args.command == "dispatch":
        result = dispatch_mod.dispatch(
            args.repo, Path(args.directive), Path(args.worktree), args.branch, args.model
        )
        print(json.dumps({"ok": result.ok, "session_id": result.session_id,
                          "pid": result.pid, "failures": result.failures}, indent=2))
        return 0 if result.ok else 1

    if args.command == "watch":
        record = watch.supervise(args.session, Path(args.directive), max_ticks=args.max_ticks)
        print(json.dumps(record.to_dict(), indent=2))
        return 0

    if args.command == "status":
        record = (
            runs.load(args.session) if args.session
            else runs.for_directive(args.repo or "", args.directive or "")
        )
        if record is None:
            print("no run record found", file=sys.stderr)
            return 1
        print(json.dumps(record.to_dict(), indent=2))
        return 0

    if args.command == "reap":
        plan = reap.plan()
        payload = {"sessions": plan.sessions, "worktrees": plan.worktrees,
                   "skipped": plan.skipped}
        if args.apply:
            payload["applied"] = reap.apply(plan)
        print(json.dumps(payload, indent=2))
        return 0

    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
