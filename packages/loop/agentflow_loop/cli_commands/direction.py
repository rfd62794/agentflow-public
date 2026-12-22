"""`agentflow direction`: a repo's direction questionnaire (docs/DIRECTION.md)
- show | ask."""

import sys

from ._shared import load_settings

NAME = "direction"


def add_parser(sub) -> None:
    dr = sub.add_parser("direction", help="a repo's direction questionnaire (docs/DIRECTION.md)")
    drsub = dr.add_subparsers(dest="direction_cmd", required=True)
    dshow = drsub.add_parser("show", help="render the answers, naming what is still unanswered")
    dshow.add_argument("repo", help="a repo name, or repo/child-id for a child project")
    dask = drsub.add_parser("ask", help="ask the next unanswered question; reads one line from stdin")
    dask.add_argument("repo", help="a repo name, or repo/child-id for a child project")
    dask.add_argument("--as", dest="actor", default=None,
                      help="the human answering (a queue actor - an agent may ask, never answer); "
                           "default DQ_ACTOR, then AGENTFLOW_AGENT, then robert-claude")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    return _direction(settings, args)


def _direction(settings, args) -> int:
    """`agentflow direction show|ask <repo>[/<child>]` - one question per
    invocation, no interactive loop, so the same flow works from a terminal, a
    chat relay or a script. A child address resolves the child's own
    DIRECTION.md through docs/children.json; `show` renders the merged
    direction, `ask` still writes one file - the child's."""
    from datetime import date
    from agentflow_board import children, direction
    if getattr(args, "actor", "") is None:
        from directive_queue_mcp.service import cli_actor
        args.actor = cli_actor()
    try:
        repo, child_id = children.resolve(args.repo)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    root = settings.workspace / repo
    try:
        d = direction.load(root, child_id)
    except KeyError:
        print(f"{args.repo}: no child {child_id!r} in docs/children.json",
              file=sys.stderr)
        return 2
    if args.direction_cmd == "show":
        if d is None:
            print(f"{args.repo}: no docs/DIRECTION.md - "
                  f"unanswered: {', '.join(direction.QUESTIONS)}")
        else:
            print(direction.render(d))
        return 0
    if d is not None and d.errors:
        for e in d.errors:
            print(f"{args.repo}: {e}", file=sys.stderr)
        return 2
    q = direction.next_question(d)
    if q is None:
        print(f"{args.repo}: all six direction questions are answered")
        return 0
    key, prompt, options = q
    print(prompt + (f" ({' | '.join(options)})" if options else ""))
    line = sys.stdin.readline().strip()
    if not line:
        print("no answer - nothing written")
        return 0
    target = root / "docs" / "DIRECTION.md"
    if child_id is not None:
        target = root / children.path_for(root, child_id) / "DIRECTION.md"
    try:
        print(direction.answer(target, key, line,
                               who=args.actor, today=date.today()))
    except PermissionError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    left = direction.unanswered(direction.load(root, child_id))
    print("unanswered: " + (", ".join(left) or "none - all six answered"))
    return 0
