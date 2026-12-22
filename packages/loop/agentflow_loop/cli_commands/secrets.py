"""`agentflow secrets`: set | check - the safe path for a provider key into the
install's secrets_file. set reads the value from a hidden prompt or stdin,
never argv; check reports presence and length only."""

from ._shared import load_settings

NAME = "secrets"


def add_parser(sub) -> None:
    sp = sub.add_parser("secrets", help="set or check a key in [install] secrets_file: "
                                        "set | check. set reads the value from a hidden "
                                        "prompt (stdin when piped), never argv; it backs "
                                        "up the file, preserves its ACL and appends an "
                                        "audit line with no value in it. check prints "
                                        "present/absent, length and whether the env var "
                                        "matches the file.")
    sp.add_argument("secrets_cmd", choices=("set", "check"))
    sp.add_argument("name", help="the key name (A-Z, 0-9, _)")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import secrets_cmd
    if args.secrets_cmd == "set":
        return secrets_cmd.set_secret(settings, args.name)
    return secrets_cmd.check_secret(settings, args.name)
