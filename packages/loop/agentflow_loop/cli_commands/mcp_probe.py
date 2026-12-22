"""`agentflow mcp-probe`: connect to an MCP server the way a client does and
print what it got."""

NAME = "mcp-probe"


def add_parser(sub) -> None:
    mp = sub.add_parser("mcp-probe", help="connect to an MCP server the way a client does "
                                          "and print what it got: initialize, tools, resources, "
                                          "prompts, whoami, hello - and one refused write with "
                                          "--expect-refusal")
    mp.add_argument("target",
                    help="an http(s)://.../mcp URL, or 'stdio' for this checkout's own "
                         "queue-server spawn")
    mp.add_argument("--token", default=None,
                    help="bearer token for an HTTP endpoint; AGENTFLOW_MCP_TOKEN is the "
                         "fallback so the token never lands in shell history")
    mp.add_argument("--expect", default=None, metavar="NAME",
                    help="the set tools/list must satisfy ('queue' = the queue server's "
                         "EXPECTED_TOOL_NAMES); a missing tool exits 1")
    mp.add_argument("--expect-refusal", action="store_true",
                    help="prove this caller cannot approve: approve_directive must refuse "
                         "and the derived actor must not be approve-capable")
    mp.add_argument("--proxy", default=None, metavar="URL",
                    help="route an http(s) target through this http:// proxy "
                         "(userspace tailscale reaches the hub's queue MCP no other "
                         "way); default: the resolved [mailbox] proxy, '' forces direct")
    mp.add_argument("--json", action="store_true", help="print the report as JSON")


def dispatch(args) -> int:
    # Settings-free like verify: a target and an optional token are all it needs -
    # the command exists for the cases where this install's config is exactly the
    # thing in doubt.
    from agentflow_loop import mcp_probe
    return mcp_probe.cli(args)
