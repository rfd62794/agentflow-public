"""`agentflow memory`: persistent cross-session memory (packages/memory)."""

import argparse

NAME = "memory"


def add_parser(sub) -> None:
    mem = sub.add_parser("memory", help="persistent cross-session memory (packages/memory): "
                                        "serve | import - `agentflow memory <verb> --help`")
    mem.add_argument("memory_args", nargs=argparse.REMAINDER,
                     help="the memory verb and its args, parsed by agentflow_memory.cli")


def dispatch(args) -> int:
    # Settings-free like mailbox: the package resolves [memory] from agentflow.toml
    # itself (config_loader.service_config), so a bare checkout can still serve.
    from agentflow_memory import cli as memory_cli
    return memory_cli.main(args.memory_args)
