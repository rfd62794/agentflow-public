"""`agentflow mailbox`: addressed messages between agents - serve | send |
read | members | ack | bridge | relay."""

import argparse
import os

NAME = "mailbox"


def mailbox_kind_choices() -> tuple[str, ...]:
    """mailbox.KINDS, imported lazily so parser building pulls no mailbox dependencies."""
    from agentflow_loop import mailbox
    return mailbox.KINDS


def mail_type_choices() -> tuple[str, ...]:
    """mail_block.REGISTRY's types (docs/MAIL_FORMATS.md), imported lazily."""
    from agentflow_loop import mail_block
    return tuple(mail_block.REGISTRY)


def _typed_args(p_) -> None:
    p_.add_argument("--type", dest="mail_type", default="", choices=mail_type_choices(),
                    help="write an agentflow/1 typed block first (docs/MAIL_FORMATS.md); "
                         "the text becomes the optional short body and --kind defaults "
                         "to the type's own kind")
    p_.add_argument("-f", "--field", dest="fields", action="append", default=[],
                    metavar="KEY=VALUE",
                    help="one block field, repeatable: -f repo=AgentFlow -f ref=#1293 "
                         "-f sha=4b28dc05")


def add_parser(sub) -> None:
    mb = sub.add_parser("mailbox", help="addressed messages between agents: the hub over the "
                                        "tailnet, else the git relay (docs/MAILBOX.md)")
    mbsub = mb.add_subparsers(dest="mailbox_cmd", required=True)
    _env = os.environ.get
    for name in ("serve", "send", "read", "triage", "members", "ack", "read-overflow"):
        p_ = mbsub.add_parser(name)
        p_.add_argument("--token-file", default=None,
                        help="shared token file (default: env AGENTFLOW_MAILBOX_TOKEN_FILE, "
                             "else [mailbox] token_file)")
        if name == "serve":
            p_.add_argument("--store", default=_env("AGENTFLOW_MAILBOX_STORE"),
                            help="the JSONL log, under state_dir (default: env "
                                 "AGENTFLOW_MAILBOX_STORE, else [mailbox] store)")
            p_.add_argument("--bind", default=None,
                            help="127.0.0.1 or this node's tailnet IP (default: [mailbox] "
                                 "serve_bind, else 127.0.0.1)")
            p_.add_argument("--port", type=int, default=8789)
            p_.add_argument("--mcp-port", type=int, default=None,
                            help="the queue MCP's Streamable HTTP port - serve also listens "
                                 "for enrolled bearer-token MCP clients on --bind:<mcp-port>/mcp "
                                 "(default: [mailbox] mcp_port, else --port + 1 = 8790)")
            p_.add_argument("--wait", type=float, default=300,
                            help="seconds to keep retrying while the bind address is not up "
                                 "yet, e.g. the tailnet IP right after a resume (default 300)")
            continue
        p_.add_argument("--hub", default=None,
                        help="http://<tailnet ip>:8789, or several comma-separated tried in "
                             "order (default: env AGENTFLOW_MAILBOX_HUB, else [mailbox] hub_url)")
        p_.add_argument("--as", dest="as_", default=None,
                        help="your agent name, e.g. claude-cloud (default: env AGENTFLOW_AGENT, "
                             "else DQ_ACTOR)")
        if name == "send":
            p_.add_argument("--to", required=True,
                            help="an agent name, all, agent:<id> (one agent) or work:<id> (a whole tree)")
            p_.add_argument("--kind", default="", choices=mailbox_kind_choices(),
                            help="type the mail (default fyi); signed as part of the message")
            p_.add_argument("--text-file", default=None,
                            help="read the message from this file (UTF-8) "
                                 "instead of the text argument - avoids shell quoting breaking a multi-line send")
            p_.add_argument("--topic", default="",
                            help="a <=80-char label grouping repeat mail - a reader sees only "
                                 "the newest message of each (from, to, topic)")
            _typed_args(p_)
            p_.add_argument("--refuse-2nd-session", action="store_true",
                            help="refuse the send when another live session holds this "
                                 "actor's session lease (default: warn and prefix the mail; "
                                 "env AGENTFLOW_SESSION_STRICT=1 or [mailbox] session_strict)")
            p_.add_argument("text", nargs="?", default=None)
        elif name == "read":
            p_.add_argument("--since", type=int, default=None,
                            help="message id to read after (default: your saved cursor)")
        elif name == "triage":
            p_.add_argument("--json", action="store_true",
                            help="print the triage dict as JSON instead of plain text")
        elif name == "read-overflow":
            p_.add_argument("mid",
                            help="the message's global id (<ULID>-<install>) - prints "
                                 "its verified full text")
        elif name == "ack":
            p_.add_argument("--upto", default=None,
                            help="mark everything up to this mid (or seq id) read, without "
                                 "listing it (a lower point never moves the cursor back)")
            p_.add_argument("--all", dest="all_", action="store_true",
                            help="mark all outstanding mail read - the bounded-read escape "
                                 "when the backlog is not worth paging through")
    br = mbsub.add_parser("bridge", help="alias for replicate: keep this install's hub and "
                                         "the git relay branch in sync (mailbox_relay)")
    br.add_argument("--agent", default=None,
                    help="unused: replication carries every agent's mail at once")
    br.add_argument("--store", default=None,
                    help="a local hub store file (default: the configured hubs, "
                         "else [mailbox] store)")
    br.add_argument("--every", type=float, default=0,
                    help="seconds between rounds; 0 (default) runs one round")
    br.add_argument("--once", action="store_true",
                    help="run one round and exit - the cron shape")
    rp = mbsub.add_parser("replicate", help="sync this install's hub with the git relay "
                                            "branch, both ways (mailbox_relay)")
    rp.add_argument("--agent", default=None, help=argparse.SUPPRESS)
    rp.add_argument("--store", default=None,
                    help="a local hub store file (default: the configured hubs, "
                         "else [mailbox] store)")
    rp.add_argument("--every", type=float, default=0,
                    help="seconds between rounds; 0 (default) runs one round")
    rp.add_argument("--once", action="store_true",
                    help="run one round and exit - the cron shape")
    rl = mbsub.add_parser("relay", help="an agent off the tailnet: read or send mail through "
                                        "the git branch every install replicates")
    rl.add_argument("relay_cmd", choices=("read", "send"))
    rl.add_argument("text", nargs="?", default=None)
    rl.add_argument("--to", default=None, help="send: an agent name, all, agent:<id> or work:<id>")
    rl.add_argument("--kind", default="", choices=mailbox_kind_choices(),
                    help="send: type the mail (default fyi)")
    rl.add_argument("--topic", default="",
                    help="send: a <=80-char label grouping repeat mail (read collapses it)")
    _typed_args(rl)
    rl.add_argument("--refuse-2nd-session", action="store_true", help=argparse.SUPPRESS)
    rl.add_argument("--as", dest="as_", default=None,
                    help="your agent name (default: env AGENTFLOW_AGENT, else claude-cloud)")
    rl.add_argument("--since", type=int, default=None, help="read: message id to read after")
    for p_ in (br, rp, rl):
        p_.add_argument("--branch", default="claude/mailbox-relay",
                        help="the relay branch (default claude/mailbox-relay)")
        p_.add_argument("--repo", default=".", help="the checkout to work from (default: here)")
        p_.add_argument("--token-file", default=None, help=argparse.SUPPRESS)
        p_.add_argument("--hub", default=None, help=argparse.SUPPRESS)
    jn = mbsub.add_parser("janitor", help="archive then prune the hub store: a dry run "
                                        "unless --apply (mailbox_janitor)")
    jn.add_argument("--apply", action="store_true",
                    help="perform the plan (still gated by [mailbox.janitor] dry_run)")
    jn.add_argument("--store", default=None,
                    help="the hub's JSONL store (default: [mailbox] store)")
    jn.add_argument("--archive-dir", default=None,
                    help="the archive directory (default: <state_dir>/mailbox-archive)")


def dispatch(args) -> int:
    # Settings-free: a hub URL, a token file and a name are all an agent needs.
    from agentflow_loop import mailbox
    return mailbox.main(args)
