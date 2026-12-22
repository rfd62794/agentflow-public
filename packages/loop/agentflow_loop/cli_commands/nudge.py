"""`agentflow nudge`: resume a dead Devin run's session with a new prompt
(live runs refuse; no cross-install)."""

import sys

from ._shared import _dispatched_scoped_as, load_settings

NAME = "nudge"


def add_parser(sub) -> None:
    ng = sub.add_parser("nudge", help="resume a dead Devin run's session with a new "
                                      "prompt (live runs refuse; no cross-install)")
    ng.add_argument("target", help="<repo>:<directive.md> or <repo>/<directive.md>")
    ng.add_argument("prompt", help="the prompt to send the resumed session")
    ng.add_argument("--as", dest="actor", default=None,
                    help="queue actor for the status note (default: cli_actor)")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    import re as _re
    from directive_queue_mcp import service as queue_service
    m = _re.fullmatch(r"(.+?)[:/]([^:/]+)", args.target)
    if not m:
        print("usage: agentflow nudge <repo>:<directive.md> \"<prompt>\"", file=sys.stderr)
        return 2
    if args.actor:
        actor = _dispatched_scoped_as(args.actor)
        if actor is None:
            print("nudge: --as may not claim a human or delegate actor from a "
                  "dispatched run", file=sys.stderr)
            return 2
    else:
        actor = queue_service.cli_actor()
    result = queue_service.nudge(m.group(1), m.group(2), args.prompt, actor=actor)
    if "error" in result:
        print(f"nudge: {result['error']}", file=sys.stderr)
        return 1
    print(f"nudged {m.group(1)}/{m.group(2)}: resumed session {result['session']} "
          f"(pid {result['pid']}, log {result['log_path']})")
    return 0
