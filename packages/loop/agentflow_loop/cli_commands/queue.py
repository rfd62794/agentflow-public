"""`agentflow queue status|set|done|claim|restamp-head|waves|ready`: the queue's
status/set_status/mark_done/interactive_claim for a shell with no MCP session (a
cloud install with no directive-queue MCP registered, an interactive pane
driving a plain terminal), plus the read-only `waves` and `ready` reports.

The CLI only forwards: every gate stays service-side and every refusal is the
service's own dict, printed unchanged. Identity is `current_actor()` exactly as
the stdio MCP server derives it - DQ_ACTOR, downgraded to plain "devin" inside
a dispatched run. An unset DQ_ACTOR refuses rather than falling back to
cli_actor()'s robert-claude default, which would turn an unconfigured caller
into Robert. There is no --as and actor=/delegated= are never passed.
"""

import json
import os
import sys

from ._shared import load_settings

NAME = "queue"


def add_parser(sub) -> None:
    qp = sub.add_parser("queue", help="read or write a directive's queue status - "
                                      "the MCP queue tools for a shell with no MCP session")
    qsub = qp.add_subparsers(dest="queue_cmd", required=True)

    st = qsub.add_parser("status", help="one directive's status plus this install's last run")
    st.add_argument("repo")
    st.add_argument("file")

    se = qsub.add_parser("set", help="write a queue status (Draft/Queued/In progress/"
                                     "Review/Blocked; approve and Done stay Robert's)")
    se.add_argument("repo")
    se.add_argument("file")
    se.add_argument("status")
    se.add_argument("--expected", required=True, metavar="STATUS",
                    help="the status you last saw; the write is refused if it changed since. "
                         "`none` means the file has no queue block yet (a new directive)")
    se.add_argument("--branch", dest="branch", default=None, metavar="B")
    se.add_argument("--assign", dest="assign", default=None, metavar="A",
                    help="assigned_to")
    se.add_argument("--note", default=None, metavar="TEXT",
                    help="appended to the status log entry")

    dn = qsub.add_parser("done", help="mark a Review/Blocked directive Done or "
                                      "Superseded (Robert's call)")
    dn.add_argument("repo")
    dn.add_argument("file")
    dn.add_argument("--outcome", choices=("Done", "Superseded"), default="Done")
    dn.add_argument("--note", default="", metavar="TEXT",
                    help="appended to the close's status log entry")

    cl = qsub.add_parser("claim", help="install Claude only: claim a Queued/Approved "
                                       "directive this session is building by hand")
    cl.add_argument("repo")
    cl.add_argument("file", nargs="?", default=None)
    cl.add_argument("branch", nargs="?", default=None,
                    help="must already be pushed to a configured remote")
    cl.add_argument("--next", dest="next_branch", default=None, metavar="BRANCH",
                    help="claim the first `queue ready` row on BRANCH instead of a named "
                         "file (needs [queue] ready_claim = true)")
    cl.add_argument("--note", required=True, metavar="TEXT",
                    help="what is being built - logged as 'interactive claim: <note>'")

    rh = qsub.add_parser("restamp-head", help="move a Review row's Head commit to its "
                                              "branch's remote tip after a post-review "
                                              "push (descendant only; replaces the "
                                              "Review -> Blocked -> Review bounce)")
    rh.add_argument("repo")
    rh.add_argument("file")
    rh.add_argument("--expected", default="Review", metavar="STATUS",
                    help="the status you last saw (default Review)")

    wv = qsub.add_parser("waves", help="read-only wave plan: batch the repo's Queued/"
                                       "Approved directives so no two in a wave share "
                                       "a cited file the overlap hold gates on")
    wv.add_argument("repo")
    wv.add_argument("--any", dest="any_mode", action="store_true",
                    help="plan on any shared cited path, not just configured hot files")
    wv.add_argument("--json", action="store_true", help="print the plan as JSON")

    rd = qsub.add_parser("ready", help="read-only: the Queued/Approved rows claimable now "
                                       "(every dispatch gate open, no live claim), in "
                                       "dispatch order")
    rd.add_argument("repo")
    rd.add_argument("--json", action="store_true",
                    help="print ready rows and every held row with its first hold")


def _waves(args, settings) -> int:
    """The read-only report: it never writes a status, never calls approve, and
    exits 0 for every repo state - a protected repo prints nothing, the same
    posture overlap_hold.hold takes."""
    from agentflow_loop import overlap_hold, queue_waves
    from directive_queue_mcp import config as qconfig
    if args.repo in getattr(qconfig, "PROTECTED_REPOS", ()):
        return 0                                       # never compare their rows
    cfg = overlap_hold._cfg(settings)
    rows = queue_waves.collect_rows(args.repo, settings.workspace)
    waves, conflicts = queue_waves.plan(
        rows, mode="any" if args.any_mode else cfg["mode"],
        hot_files=cfg["hot_files"])
    if args.json:
        print(json.dumps(queue_waves.as_json(waves, conflicts)))
    else:
        for line in queue_waves.report_lines(waves, conflicts):
            print(line)
    return 0


def _ready(args) -> int:
    """The read-only view: no fetch, no push, no lease, no log line, exit 0 for
    every repo state - a protected or excluded repo prints nothing."""
    from directive_queue_mcp import ready
    view = ready.view(args.repo)
    if view.off_limits:
        return 0
    if args.json:
        print(json.dumps(view.as_json(), default=str))
    else:
        for line in ready.report_lines(view):
            print(line)
    return 0


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    # waves and ready are reports, not queue writes - they need no actor identity.
    if args.queue_cmd == "waves":
        return _waves(args, settings)
    if args.queue_cmd == "ready":
        return _ready(args)
    if not os.environ.get("DQ_ACTOR"):
        print("set DQ_ACTOR to this session's queue identity", file=sys.stderr)
        return 2
    # The service is imported only after load_settings exported WORKSPACE_ROOT
    # and AGENTFLOW_CONFIG: the queue binds both at import time.
    from directive_queue_mcp import service
    if args.queue_cmd == "status":
        out = service.status(args.repo, args.file)
    elif args.queue_cmd == "set":
        # `none` is how the refusal names a file with no queue block yet, so the
        # same word reaches the store as None: without it a new directive could
        # never take its first status from the CLI ("now none, expected none").
        expected = None if args.expected.strip().lower() == "none" else args.expected
        out = service.set_status(args.repo, args.file, args.status, expected,
                                 assigned_to=args.assign, branch=args.branch,
                                 note=args.note)
    elif args.queue_cmd == "restamp-head":
        out = service.restamp_head(args.repo, args.file, args.expected)
    elif args.queue_cmd == "claim":
        from directive_queue_mcp import interactive_claim
        if args.next_branch is not None:
            if args.file is not None or args.branch is not None:
                print("--next takes the branch itself: queue claim <repo> --next <branch>",
                      file=sys.stderr)
                return 2
            out = interactive_claim.claim_next(args.repo, args.next_branch, args.note)
        elif args.file is None or args.branch is None:
            print("queue claim needs <repo> <file> <branch>, or <repo> --next <branch>",
                  file=sys.stderr)
            return 2
        else:
            out = interactive_claim.claim(args.repo, args.file, args.branch, args.note)
    else:
        out = service.mark_done(args.repo, args.file, outcome=args.outcome,
                                note=args.note or "")
    print(json.dumps(out, default=str))
    if "error" in out:
        print(out["error"], file=sys.stderr)
        return 1
    return 0
