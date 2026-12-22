"""`agentflow thread`: named shared threads between the agents on one
install - post | read | list (docs/THREADS.md)."""

import sys
from pathlib import Path

from ._shared import load_settings

NAME = "thread"


def _kind_choices() -> tuple[str, ...]:
    """threads.KINDS, imported lazily so parser building pulls no dependencies."""
    from agentflow_loop import threads
    return threads.KINDS


def add_parser(sub) -> None:
    th = sub.add_parser("thread", help="named shared threads between the agents on one "
                                       "install: post | read | list (docs/THREADS.md)")
    tsub = th.add_subparsers(dest="thread_cmd", required=True)
    p = tsub.add_parser("post", help="append one entry to a thread")
    p.add_argument("name", help="the thread name ([a-z0-9_-], <=64 chars)")
    p.add_argument("--as", dest="as_", default=None,
                   help="the posting actor (default: DQ_ACTOR, then AGENTFLOW_AGENT, "
                        "then robert-claude)")
    p.add_argument("--text-file", required=True,
                   help="UTF-8 file with the entry text - quoting a multi-line post "
                        "on argv is how entries get mangled")
    p.add_argument("--kind", default="note", choices=_kind_choices(),
                   help="the entry's kind (default note)")
    p.add_argument("--ref", action="append", default=[], metavar="KEY=VALUE",
                   help="a structured pointer a peer can act on; repeatable, keys: "
                        "repo, directive, pr, branch, sha")
    r = tsub.add_parser("read", help="read a thread's entries, oldest first")
    r.add_argument("name", help="the thread name")
    r.add_argument("--since", type=int, default=None,
                   help="the seq cursor: only entries after it print (a reader's own "
                        "position - it is never saved or advanced for you)")
    r.add_argument("--last", type=int, default=None,
                   help="print at most the newest N entries")
    tsub.add_parser("list", help="the named threads, most recently active first")


def _post(args, settings) -> int:
    from agentflow_loop import threads
    actor = args.as_
    if actor is None:
        from directive_queue_mcp.service import cli_actor
        actor = cli_actor()
    try:
        text = Path(args.text_file).read_text(encoding="utf-8")
    except OSError as exc:
        print(f"thread: --text-file: {exc}", file=sys.stderr)
        return 2
    try:
        entry = threads.post(settings.state_dir, args.name, actor, text,
                             kind=args.kind, refs=threads.parse_refs(args.ref))
    except threads.ThreadError as exc:
        print(f"thread: {exc}", file=sys.stderr)
        return 2
    print(f"posted #{entry['seq']} to {args.name}")
    return 0


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import threads
    if args.thread_cmd == "post":
        return _post(args, settings)
    if args.thread_cmd == "list":
        rows = threads.list_threads(settings.state_dir)
        if not rows:
            print("no threads")
            return 0
        for row in rows:
            print(f"{row['name']}: {row['entries']} entries, "
                  f"last {row['last_ts'] or 'never'} ({row['last_actor'] or '?'})")
        return 0
    # read
    try:
        entries = threads.read(settings.state_dir, args.name,
                               since=args.since, last=args.last)
    except threads.ThreadError as exc:
        print(f"thread: {exc}", file=sys.stderr)
        return 2
    if not entries:
        print(f"thread '{args.name}': no entries")
        return 0
    for entry in entries:
        print(threads.format_entry(entry))
    return 0
