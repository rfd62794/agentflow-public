"""Registration shim for ``agentflow spool``; the implementation is in spool/cli.py."""

from agentflow_loop.spool.cli import add_parser, dispatch

NAME = "spool"
