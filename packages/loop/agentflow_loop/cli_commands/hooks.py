"""`agentflow hooks`: the golden-path pre-push hook and the Claude Code
subagent-allowance gate - install | show | agent-gate | agent-start |
agent-release."""

NAME = "hooks"


def add_parser(sub) -> None:
    hk = sub.add_parser("hooks", help="the golden-path pre-push hook (local CI; docs-only "
                                      "pushes skip it): install | show | guard (the "
                                      "live-checkout main guard); the Claude Code "
                                      "subagent-allowance gate: agent-gate | agent-start | "
                                      "agent-release")
    hk.add_argument("hooks_cmd", choices=("install", "show", "guard", "agent-gate", "agent-start",
                                           "agent-release"))
    hk.add_argument("--repo", default=".", help="the checkout (default: here)")
    hk.add_argument("--check", default=None,
                    help='install: the check command, e.g. "uv run pytest -q"')
    hk.add_argument("--docs-only", dest="docs_only", default=None,
                    help='install: docs-only patterns (default "docs/ *.md")')
    hk.add_argument("--force", action="store_true",
                    help="install: replace a different existing hook (kept as pre-push.bak)")


def dispatch(args) -> int:
    # Settings-free like verify: a git checkout is all it needs.
    from agentflow_loop import hooks
    return hooks.main(args)
