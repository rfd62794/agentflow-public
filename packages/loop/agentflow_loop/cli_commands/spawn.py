"""`agentflow spawn`: spawn a child directive under a live parent - the
queue's create verb for a shell with no MCP session."""

import sys
from pathlib import Path

from ._shared import _dispatched_scoped_as, load_settings

NAME = "spawn"


def add_parser(sub) -> None:
    sp = sub.add_parser("spawn", help="spawn a child directive under a live parent - the "
                                      "queue's create verb for a shell with no MCP session")
    sp.add_argument("repo")
    sp.add_argument("slug", help="passed to service.create as filename; may be just a slug")
    sp.add_argument("--parent", required=True, help="the parent directive's filename")
    sp.add_argument("--kind", default=None)
    sp.add_argument("--title", default=None,
                    help="default: the slug, underscores turned into spaces, title-cased")
    sp.add_argument("--body-file", dest="body_file", type=Path, default=None,
                    help="a file whose contents become the child's body (default: empty)")
    sp.add_argument("--assign", dest="assign", default=None, metavar="ASSIGNEE",
                    help="assigned_to (default: the parent's own)")
    sp.add_argument("--model", default=None)
    sp.add_argument("--where", choices=("local", "cloud-devin", "cloud-claude"),
                    default="local", help="where the child runs (default: local)")
    sp.add_argument("--pr", type=int, default=None, metavar="N",
                    help="cloud-devin pilot only: review pull request N "
                    "(read-only; required on pilot installs)")
    sp.add_argument("--dry-run", dest="dry_run", action="store_true",
                    help="cloud-devin only: print the session request, send nothing")
    sp.add_argument("--as", dest="actor", default=None,
                    help="queue actor (default: cli_actor)")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    if getattr(args, "where", "local") != "local":
        from agentflow_loop.cloud_agents import spawn_dry_run
        return spawn_dry_run.run(args, settings)
    import json as _json
    from directive_queue_mcp import service as queue_service
    title = args.title or " ".join(
        p[:1].upper() + p[1:] for p in args.slug.split("_") if p)
    body = ""
    if args.body_file is not None:
        try:
            body = args.body_file.read_text(encoding="utf-8")
        except OSError as exc:
            print(f"spawn: --body-file {args.body_file}: {exc}", file=sys.stderr)
            return 2
    if args.actor:
        actor = _dispatched_scoped_as(args.actor)
        if actor is None:
            print("spawn: --as may not claim a human or delegate actor from a "
                  "dispatched run", file=sys.stderr)
            return 2
    else:
        actor = queue_service.cli_actor()
    result = queue_service.create(args.repo, args.slug, parent=args.parent,
                                  status="Queued", title=title, body=body,
                                  assigned_to=args.assign, model=args.model,
                                  kind=args.kind, actor=actor)
    if "error" in result:
        print(f"spawn: {result['error']}", file=sys.stderr)
        return 1
    print(_json.dumps(result))
    return 0
