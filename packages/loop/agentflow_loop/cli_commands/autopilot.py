"""`agentflow autopilot`: a signed, expiring, named grant above the
self-propel defaults - on | off | status | report."""

import sys

from agentflow_loop import autopilot, power

from ._shared import load_settings

NAME = "autopilot"


def add_parser(sub) -> None:
    aup = sub.add_parser("autopilot", help="a signed, expiring, named grant above the self-propel "
                                           "defaults - see docs/superpowers/specs/2026-09-24-autopilot-mode.md")
    apsub = aup.add_subparsers(dest="autopilot_cmd", required=True)
    apon = apsub.add_parser("on")
    apon.add_argument("--until", required=True, help="ISO datetime or a power.py-style duration ('4h')")
    apon.add_argument("--grant", action="append", required=True, dest="grants",
                      help="repeatable; one of: " + ", ".join(autopilot.CATALOGUE))
    apsub.add_parser("off")
    apsub.add_parser("status")
    apr = apsub.add_parser("report")
    apr.add_argument("--since", default=None)


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from datetime import datetime
    now = datetime.now().astimezone()
    if args.autopilot_cmd == "status":
        print(autopilot.status_line(now=now))
        return 0
    if args.autopilot_cmd == "report":
        since = None
        if args.since:
            since = datetime.fromisoformat(args.since)
            if since.tzinfo is None:
                since = since.astimezone()
        print(autopilot.report(since=since, workspace=settings.workspace,
                               brief_path=settings.brief_file, now=now))
        return 0
    if args.autopilot_cmd == "on":
        try:
            until = datetime.fromisoformat(args.until)
            if until.tzinfo is None:
                until = until.astimezone()
        except ValueError:
            delta = power.parse_duration(args.until)
            if delta is None:
                print(f"bad --until {args.until!r}: want an ISO datetime or a "
                      "duration like 4h or 90m", file=sys.stderr)
                return 2
            until = now + delta
    from directive_queue_mcp.service import cli_actor
    actor = cli_actor()
    try:
        if args.autopilot_cmd == "on":
            path = autopilot.on(settings, until, tuple(args.grants),
                                actor=actor, now=now)
        else:
            path = autopilot.off(settings, actor=actor, now=now)
    except autopilot.AutopilotError as exc:
        print(f"autopilot: {exc}", file=sys.stderr)
        return 2
    print(f"wrote {path} - commit it so peers can verify the grant first-hand")
    return 0
