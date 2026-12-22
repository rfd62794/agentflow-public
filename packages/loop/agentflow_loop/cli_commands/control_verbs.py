"""`agentflow approve` / `agentflow dispatch`: thin verbs over the same
service calls as the MCP tools approve_directive / dispatch_directive
(packages/queue/directive_queue_mcp/server.py) - reach for a client with no
MCP session (the IDE extension, a shell), never authority.

The wrapper adds no policy: the lint gate, WIP and overlap and dependency
holds, host deferral and every refusal come from service.approve /
service.redispatch and are relayed verbatim with exit 1. The actor is the
CLI's resolved actor for queue writes (service.cli_actor) - there is no
--as. control_verbs_args owns the parsers and the --json shape.
"""

import json
import sys

from . import control_verbs_args
from ._shared import load_settings

NAME = "approve"


def add_parser(sub) -> None:
    control_verbs_args.add_approve_parser(sub)


def dispatch(args) -> int:
    return _run(args, "approve")


class _Dispatch:
    """`agentflow dispatch` - same module, its own NAME so cli.py routes it
    (the catchup.SEEN shape)."""

    NAME = "dispatch"

    def add_parser(self, sub) -> None:
        control_verbs_args.add_dispatch_parser(sub)

    def dispatch(self, args) -> int:
        return _run(args, "dispatch")


DISPATCH = _Dispatch()


def _run(args, verb: str) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    bad_reason = control_verbs_args.reason_error(args)
    if bad_reason:
        print(f"{verb}: {bad_reason}", file=sys.stderr)
        return 2
    # The service is imported only after load_settings exported WORKSPACE_ROOT
    # and AGENTFLOW_CONFIG: the queue binds both at import time (queue.py's seam).
    from directive_queue_mcp import service
    if verb == "approve":
        out = service.approve(args.repo, args.file, assigned_to=args.assign,
                              base_branch=args.base_branch, force=args.force,
                              lint_override=args.lint_override,
                              actor=service.cli_actor())
    else:
        out = service.redispatch(args.repo, args.file, actor=service.cli_actor(),
                                 **({"force": args.force} if args.force else {}))
    if args.json:
        out = control_verbs_args.result(out)
    print(json.dumps(out, default=str))
    if "error" in out:
        print(out["error"], file=sys.stderr)
        return 1
    return 0
