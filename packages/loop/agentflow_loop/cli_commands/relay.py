"""`agentflow relay`: run a chat command on a peer install over the fast
path."""

from ._shared import load_settings

NAME = "relay"


def add_parser(sub) -> None:
    rl = sub.add_parser("relay", help="run a chat command on a peer install over the fast path")
    rl.add_argument("install", help="the peer's install name or alias, e.g. tower-b or tower")
    rl.add_argument("command", nargs="+", help="the command, e.g. `status` or `queue AgentFlow`")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    # Thin wrapper over Services.relay: the peer sees the caller's actor -
    # this install's scoped human actor (robert-claude-tower/-laptop) at a
    # keyboard, the agent's own name when an agent runs it (service.cli_actor).
    from agentflow_chat.message import Message
    from agentflow_chat.services import AgentFlowServices
    from directive_queue_mcp.service import cli_actor
    actor = cli_actor()
    command = " ".join(args.command)
    msg = Message("cli", "relay", actor, command)
    print(AgentFlowServices(settings, actor=actor).relay(args.install, command, msg))
    return 0
