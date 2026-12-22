"""`agentflow grokbot`: call Grok Bot through the mailbox, and answer as it - call | inbox |
reply | replies | status (docs/GROKBOT.md). A thin shell over grokbot_adapter; the transport
is the git relay branch every install already has (docs/MAILBOX.md)."""

import argparse
import json
import os
import sys
from pathlib import Path

NAME = "grokbot"


def add_parser(sub) -> None:
    gb = sub.add_parser("grokbot", help="call Grok Bot through the mailbox relay, or answer "
                                        "as it: call | inbox | reply | replies | status "
                                        "(docs/GROKBOT.md)")
    gsub = gb.add_subparsers(dest="grokbot_cmd", required=True)

    def common(p, as_default_note):
        p.add_argument("--as", dest="as_", default=None,
                       help=f"your agent name (default: env AGENTFLOW_AGENT, else {as_default_note})")
        p.add_argument("--branch", default="claude/mailbox-relay",
                       help="the relay branch (default claude/mailbox-relay)")
        p.add_argument("--repo", default=".",
                       help="the checkout whose remote carries the relay (default: here)")
        p.add_argument("--remote", default=None,
                       help="the git remote to use (default: env AGENTFLOW_MAILBOX_RELAY_REMOTE, "
                            "else origin)")
        p.add_argument("--json", action="store_true", help="print JSON instead of text")

    c = gsub.add_parser("call", help="open a call: send a directive (default to grokbot) and "
                                     "print its call id; --wait blocks for the answer")
    common(c, "claude-cloud")
    c.add_argument("--to", default="grokbot",
                   help="who to call (default grokbot; grokbot itself uses --to claude-cloud "
                        "for the secondary direction)")
    c.add_argument("--text-file", default=None, help="read the directive from this UTF-8 file")
    c.add_argument("--kind", default="request", choices=("request", "handoff", "fyi"))
    c.add_argument("--wait", type=float, default=0, metavar="SECONDS",
                   help="poll for a closing reply up to this long (default: do not wait)")
    c.add_argument("--poll", type=float, default=15, metavar="SECONDS")
    c.add_argument("text", nargs="?", default=None)

    i = gsub.add_parser("inbox", help="the open calls waiting on this agent (default grokbot)")
    common(i, "grokbot")
    i.add_argument("--allow-untrusted", action="store_true",
                   help="also list callers outside [grokbot] callers, marked UNTRUSTED "
                        "(default: they are dropped - strict callers)")
    i.add_argument("--strict-callers", action="store_true", help=argparse.SUPPRESS)

    r = gsub.add_parser("reply", help="answer a call: ack | working | done | failed | "
                                      "declined | needs-human")
    common(r, "grokbot")
    r.add_argument("call_id")
    r.add_argument("--status", required=True,
                   choices=("ack", "working", "done", "failed", "declined", "needs-human"))
    r.add_argument("--to", default="", help="who to answer (default: whoever sent the call)")
    r.add_argument("--text-file", default=None)
    r.add_argument("text", nargs="?", default=None)

    rs = gsub.add_parser("replies", help="the answers that came back to a call you opened")
    common(rs, "claude-cloud")
    rs.add_argument("call_id")

    st = gsub.add_parser("status", help="relay reachability and the open/closed call counts")
    common(st, "grokbot")


def _grokbot_block() -> dict:
    """The `[grokbot]` table of agentflow.toml ({} when absent) - today just `callers`."""
    import tomllib
    from directive_queue_mcp import config
    path = config._config_path(os.environ)
    if not path:
        return {}
    try:
        with open(path, "rb") as handle:
            block = tomllib.load(handle).get("grokbot", {})
    except OSError:
        return {}
    except tomllib.TOMLDecodeError as exc:
        print(f"grokbot: warning: {path} is not valid TOML ({exc}); using the default "
              f"callers", file=sys.stderr)
        return {}
    return block if isinstance(block, dict) else {}


def _reply_lines(got) -> str:
    return "\n".join(f"[{g['status']}] {g['from']} ({'signed' if g.get('verified') is True else 'SIGNATURE FAILED' if g.get('verified') is False else 'unsigned'}): {g['body']}"
                     for g in got)


def _extra() -> list[str]:
    from directive_queue_mcp import mailbox_client
    from agentflow_loop import mailbox_relay as mr
    return mr.relay_agents(mailbox_client.config_block())


def _body(args) -> str:
    if args.text_file:
        return Path(args.text_file).read_text(encoding="utf-8").rstrip("\n")
    return args.text or ""


def _out(args, payload, text: str) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True) if args.json else text)


def dispatch(args) -> int:
    from agentflow_loop import grokbot_adapter as ga
    from agentflow_loop import mailbox_relay as mr
    remote = args.remote or os.environ.get("AGENTFLOW_MAILBOX_RELAY_REMOTE") or "origin"
    branch = mr.Branch(ga.repo_arg(args.repo), args.branch, remote=remote)
    agent = args.as_ or os.environ.get("AGENTFLOW_AGENT") or \
        ("grokbot" if args.grokbot_cmd in ("inbox", "reply", "status") else mr.DEFAULT_AGENT)
    callers = ga.callers_from(_grokbot_block())
    try:
        cmd = args.grokbot_cmd
        if cmd == "call":
            body = _body(args)
            if not body.strip():
                print("grokbot call: give the directive as text or --text-file", file=sys.stderr)
                return 2
            call_id = ga.open_call(branch, agent, args.to, body, extra=_extra(), kind=args.kind)
            if args.wait <= 0:
                _out(args, {"call_id": call_id, "to": args.to},
                     f"call {call_id} sent to {args.to}")
                return 0
            got = ga.wait_for_close(branch, agent, call_id, timeout_s=args.wait,
                                    poll_s=args.poll, expected_from=args.to)
            closed = [g for g in got if ga.is_valid_closer(g, args.to)]
            _out(args, {"call_id": call_id, "replies": got, "closed": bool(closed)},
                 _reply_lines(got) or f"call {call_id}: no reply yet")
            return 0 if closed and closed[-1]["status"] == "done" else (1 if closed else 3)
        if cmd == "inbox":
            calls = ga.pending(branch, agent, callers=callers,
                               strict_callers=not args.allow_untrusted)
            _out(args, calls, "\n".join(
                f"{c['call_id']}  from {c['from']}"
                f"{'' if c['trusted'] else ' (UNTRUSTED caller)'}  [{c['verified']}]\n"
                f"    {c['body']}" for c in calls) or "no open calls")
            return 0
        if cmd == "reply":
            body = _body(args)
            if not body.strip():
                print("grokbot reply: give the answer as text or --text-file", file=sys.stderr)
                return 2
            mid = ga.reply(branch, agent, args.call_id, args.status, body, to=args.to,
                           extra=_extra())
            _out(args, {"mid": mid, "call_id": args.call_id, "status": args.status},
                 f"replied {args.status} to call {args.call_id} ({mid})")
            return 0
        if cmd == "replies":
            got = ga.replies(branch, agent, args.call_id)
            _out(args, got, _reply_lines(got) or "no replies yet")
            return 0
        info = ga.status(branch, agent, callers=callers)
        _out(args, info, f"{agent}: relay {'reachable' if info['reachable'] else 'UNREACHABLE'}, "
                         f"{info['pending']} open call(s), {info['closed']} closed")
        return 0 if info["reachable"] else 1
    except (ga.GrokbotError, mr.RelayError, OSError, ValueError) as exc:
        print(f"grokbot: {exc}", file=sys.stderr)
        return 2
