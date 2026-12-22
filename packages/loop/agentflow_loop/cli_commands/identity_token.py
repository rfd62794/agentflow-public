"""`agentflow identity-token`: bearer tokens for the queue MCP's HTTP endpoint
- enroll | revoke | rotate | list."""

import sys

from ._shared import load_settings

NAME = "identity-token"


def add_parser(sub) -> None:
    idt = sub.add_parser(
        "identity-token",
        help="bearer tokens for the queue MCP's HTTP endpoint (`agentflow mailbox serve` "
             "listens for them on --mcp-port, default 8790): enroll | revoke | rotate | list. "
             "A token prints exactly once, at enroll/rotate - list never shows one")
    idt.add_argument("token_cmd", choices=("enroll", "revoke", "rotate", "list"))
    idt.add_argument("entity", nargs="?", default=None,
                     help="the client's name, e.g. claude-desktop or devin-ide "
                          "(required for enroll, revoke, rotate)")
    idt.add_argument("--role", default=None,
                     choices=("observer", "worker", "delegate", "approver"),
                     help="enroll: the token's role - observer is read-only, worker is "
                          "dispatch territory, approver is Robert's own (required)")
    idt.add_argument("--install", default=None,
                     help="enroll: which install the actor speaks for - honored only when "
                          "the actor it derives is one of Robert's own")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from directive_queue_mcp import entity_tokens
    try:
        return _identity_token(args, settings, entity_tokens)
    except entity_tokens.EntityTokenError as exc:
        print(f"identity-token: {exc}")
        return 1


def _identity_token(args, settings, entity_tokens) -> int:
    """enroll | revoke | rotate | list for the queue MCP's enrolled bearer tokens
    (<state_dir>/identity/entities.json). The token is a random bearer secret: it
    prints exactly once here, at enroll and rotate, and `list` only ever shows
    entity/role/install/created_at - never the token, never even its hash."""
    cmd = args.token_cmd
    if cmd == "list":
        rows = entity_tokens.list_entities(settings.state_dir)
        for row in rows:
            print(f"{row['entity']:<24} role={row['role']}  "
                  f"install={row['install'] or '-'}  created {row['created_at']}")
        if not rows:
            print("no entities enrolled - `agentflow identity-token enroll "
                  "<entity> --role <role>` mints one")
        return 0
    if not args.entity:
        print("identity-token: entity is required for enroll, revoke and rotate",
              file=sys.stderr)
        return 2
    if cmd == "revoke":
        if entity_tokens.revoke(settings.state_dir, args.entity):
            print(f"{args.entity} revoked - its token is dead now")
            return 0
        print(f"identity-token: {args.entity} is not enrolled", file=sys.stderr)
        return 1
    if cmd == "enroll":
        if not args.role:
            print("identity-token: enroll needs --role "
                  "(observer|worker|delegate|approver)", file=sys.stderr)
            return 2
        token = entity_tokens.enroll(settings.state_dir, args.entity, args.role,
                                     install=args.install)
        print(token)
        print(f"^ {args.entity} enrolled (role={args.role}) - hand this token to "
              "the client; it is never shown again, only rotated")
        return 0
    token = entity_tokens.rotate(settings.state_dir, args.entity)
    print(token)
    print(f"^ {args.entity}'s token rotated - the old one is dead; update the "
          "client's config")
    return 0
