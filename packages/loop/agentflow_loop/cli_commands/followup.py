"""`agentflow followup`: the follow-up inbox (docs/FOLLOWUPS.md) - add | list |
done | promote."""

import sys

from agentflow_loop import config

from ._shared import load_settings

NAME = "followup"


def add_parser(sub) -> None:
    fu = sub.add_parser("followup", help="the follow-up inbox (docs/FOLLOWUPS.md): one line for "
                                         "each small finding that is not a directive yet")
    fusub = fu.add_subparsers(dest="followup_cmd", required=True)
    fadd = fusub.add_parser("add", help="append one line")
    fadd.add_argument("text")
    fadd.add_argument("--source", default=None, help="where it came from, e.g. 'mail #238'")
    flist = fusub.add_parser("list", help="open items, oldest first")
    flist.add_argument("--all", action="store_true", help="include closed items")
    fdone = fusub.add_parser("done", help="close items, naming where they went")
    fdone.add_argument("ids", nargs="+", help="e.g. F11 F12")
    fdone.add_argument("--to", required=True,
                       help="a directive filename, a PR, or 'dropped: <reason>'")
    fpro = fusub.add_parser("promote", help="write a Draft directive carrying the items, "
                                            "then close them")
    fpro.add_argument("ids", nargs="+", help="e.g. F9 F10")
    fpro.add_argument("--title", required=True)
    fpro.add_argument("--file", required=True, help="<name>_Directive.md, created under "
                                                    "docs/directives/")
    for p_ in (fadd, fdone, fpro):
        p_.add_argument("--as", dest="actor", default=None,
                        help="queue actor (default DQ_ACTOR, then AGENTFLOW_AGENT, "
                             "then robert-claude)")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    return _followup(settings, args)


def _followup(settings, args) -> int:
    """`agentflow followup add|list|done|promote` over docs/FOLLOWUPS.md in this
    checkout - the file is tracked, so both installs share the inbox through git."""
    import re
    from datetime import datetime
    from agentflow_loop import followups
    path = config.REPO_ROOT / "docs" / "FOLLOWUPS.md"
    if args.followup_cmd == "list":
        items = followups.load(path)
        shown = items if args.all else [i for i in items if not i.closed]
        for i in shown:
            print(followups.render_line(i))
        if not shown:
            print("no open follow-ups" if not args.all else "no follow-ups yet")
        return 0
    actor = args.actor
    if actor is None:
        from directive_queue_mcp.service import cli_actor
        actor = cli_actor()
    now = datetime.now()
    try:
        ids = [int(str(i).lstrip("Ff")) for i in getattr(args, "ids", []) or []]
        if args.followup_cmd == "add":
            item = followups.add(path, args.text, actor, now, source=args.source)
            print(f"F{item.n} added")
            return 0
        if args.followup_cmd == "done":
            closed = followups.close(path, ids, args.to, now, actor=actor)
            print(f"closed {', '.join(f'F{i.n}' for i in closed)} -> {args.to}")
            return 0
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*_Directive\.md", args.file):
            print("--file must end in _Directive.md", file=sys.stderr)
            return 2
        out = followups.promote(path, ids, config.REPO_ROOT / "docs" / "directives" / args.file,
                                args.title, actor, now)
        print(f"wrote {out.name} (Draft); closed {', '.join(f'F{n}' for n in ids)}")
        return 0
    except (followups.FollowupError, ValueError) as exc:
        print(f"followup: {exc}", file=sys.stderr)
        return 2
