"""`agentflow backlog`: the policy backlog generator - sweep."""

import sys

from ._shared import load_settings

NAME = "backlog"


def add_parser(sub) -> None:
    bl = sub.add_parser("backlog", help="the policy backlog generator")
    blsub = bl.add_subparsers(dest="backlog_cmd", required=True)
    sw = blsub.add_parser("sweep", help="write one Queued directive per finding of a kind, "
                                        "ignoring the daily cap and priority order")
    sw.add_argument("--kind", required=True, help="e.g. missing-roadmap")
    sw.add_argument("--dry-run", action="store_true", help="list what would be written")
    blsub.add_parser("measure", help="refresh the stale quality-floor suite/coverage "
                                     "measurements - spawned detached by the tick, "
                                     "never run by hand")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    import dataclasses
    from datetime import datetime
    from agentflow_loop import backlog
    policy = backlog.load_policy(settings.backlog_policy)
    # same guard as the tick: a protected repo in the policy file must never
    # be scanned or written into, no matter which command asks.
    policy = dataclasses.replace(
        policy, repos=tuple(r for r in policy.repos if r not in settings.protected))
    if args.backlog_cmd == "measure":
        return _measure(settings, policy)
    result = backlog.sweep(settings.workspace, policy, args.kind, datetime.now(),
                           dry_run=args.dry_run, state_dir=settings.state_dir)
    if result.get("error"):
        print(f"backlog sweep: {result['error']}", file=sys.stderr)
        return 2
    verb = "would write" if args.dry_run else "wrote"
    for item in result["written"]:
        print(f"{verb} {item}")
    for item in result["skipped"]:
        print(f"skipped {item}")
    print(f"{result['found']} finding(s): {len(result['written'])} "
          f"{'to write' if args.dry_run else 'written'}, "
          f"{len(result['skipped'])} skipped")
    return 0


def _measure(settings, policy) -> int:
    """The detached measurement worker: single-flight on quality.LOCK_NAME, one
    pass over the stale entries, every suite behind the heavy-test slot."""
    from agentflow_loop import backlog, quality
    from agentflow_loop.pulse_steps import _log
    from agentflow_loop.verify_lane import _LaneLock
    lock = _LaneLock(settings.state_dir, name=quality.LOCK_NAME, info={"verb": "backlog measure"})
    if not lock.try_acquire():
        return 0                            # another worker is measuring
    try:
        result = backlog.measure_quality(settings.workspace, policy, settings.state_dir,
                                         log=lambda line: _log(settings, line))
        if result["measured"] or result["deferred"] or result["skipped"]:
            _log(settings, f"quality measure: measured={result['measured']} "
                           f"skipped={result['skipped']} deferred={result['deferred']}")
    finally:
        lock.release()
    return 0
