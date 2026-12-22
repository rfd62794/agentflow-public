"""Argument parsing for `agentflow approve` / `agentflow dispatch` and their
`--json` result shape: one object, the service result plus `schema`
("control/1" - the Cli_Json_Contract versioning rule applied to the control
verbs' result).

The option list mirrors the MCP tools (server.py's approve_directive /
dispatch_directive) and adds one thing: approve carries --assign,
--base-branch and the two overrides --force/--lint-override; dispatch carries
only --force, the hand override of the provider lane-limit block (a person's
escape, not on the MCP tool). Each override requires a non-empty reason. No
identity flag exists - the actor is the CLI-resolved cli_actor, never a
flag-supplied one.
"""

SCHEMA = "control/1"


def _control_args(p) -> None:
    p.add_argument("repo")
    p.add_argument("file")
    p.add_argument("--json", action="store_true",
                   help=f"print the service result as one JSON object carrying "
                        f"schema {SCHEMA!r}")


def add_approve_parser(sub):
    """`agentflow approve <repo> <file>` - service.approve's surface."""
    ap = sub.add_parser(
        "approve", allow_abbrev=False,          # "--as" must not alias "--assign"
        help="approve a Queued directive and hand it to its assignee - "
             "approve_directive for a client with no MCP session")
    _control_args(ap)
    ap.add_argument("--assign", dest="assign", default=None, metavar="A",
                    help="assigned_to (default: the directive's own)")
    ap.add_argument("--base-branch", dest="base_branch", default=None, metavar="B",
                    help="a later phase builds on an earlier phase's Review branch")
    ap.add_argument("--force", dest="force", default=None, metavar="REASON",
                    help="WIP-cap override - a non-empty reason, logged verbatim")
    ap.add_argument("--lint-override", dest="lint_override", default=None,
                    metavar="REASON",
                    help="approve past error-level lint findings - a non-empty "
                         "reason, logged verbatim")
    return ap


def add_dispatch_parser(sub):
    """`agentflow dispatch <repo> <file>` - service.redispatch's surface:
    dispatch_directive plus the lane-limit override."""
    dp = sub.add_parser(
        "dispatch", allow_abbrev=False,
        help="retry launching an Approved directive whose dispatch failed - "
             "dispatch_directive for a client with no MCP session")
    _control_args(dp)
    dp.add_argument("--force", dest="force", default=None, metavar="REASON",
                    help="dispatch past a provider lane-limit block (that gate only; "
                         "no other hold) - a non-empty reason, logged verbatim")
    return dp


def reason_error(args) -> str | None:
    """--force / --lint-override each require a non-empty reason: an absent
    flag is fine, a blank one is a usage error refused before the service is
    ever called (dispatch declares only --force)."""
    for opt in ("force", "lint_override"):
        value = getattr(args, opt, None)
        if value is not None and not value.strip():
            return f"--{opt.replace('_', '-')} requires a non-empty reason"
    return None


def result(out: dict) -> dict:
    """The --json object: the service's own result plus `schema` - the wrapper
    adds the contract's version marker and nothing else."""
    return {**out, "schema": SCHEMA}
