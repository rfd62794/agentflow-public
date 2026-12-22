"""`agentflow setup`: first-run wizard - writes agentflow.toml, registers MCP +
tasks."""

NAME = "setup"


def add_parser(sub) -> None:
    sp = sub.add_parser("setup", help="first-run wizard: writes agentflow.toml, registers MCP + tasks")
    sp.add_argument("--allowlist", action="store_true",
                    help="only merge the overseer beat's read-only permission allowlist "
                         "into <workspace>/.claude/settings.json; no wizard, no prompts")


def dispatch(args) -> int:
    # Before config.load(): the wizard is what creates agentflow.toml.
    from agentflow_loop import setup
    return setup.run(allowlist_only=bool(getattr(args, "allowlist", False)))
