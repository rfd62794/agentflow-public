"""`agentflow overseer`: overseer-pane helpers and the entity verbs -
`status` prints the six-line digest (mail, sync, children, queue, services,
beat); `join`/`whoami`/`list`/`leave` are the multi-instance lifecycle verbs,
`claim`/`release`/`handoff`/`signal` the action-lease and beat-signal verbs,
and `migrate-legacy-scratch` the one-time scratch migration
(cli_commands/overseer_entities.py; multi-instance spec §3/§8/§9/§11)."""

from pathlib import Path

from . import overseer_entities, overseer_sessions
from ._shared import load_settings

NAME = "overseer"


def add_parser(sub) -> None:
    ov = sub.add_parser("overseer", help="overseer-pane helpers and multi-instance "
                                       "entity verbs: `status` prints the six-line "
                                       "digest; `join`/`whoami`/`list`/`leave` are "
                                       "an entity's lifecycle; `claim`/`release`/"
                                       "`handoff` manage entity action leases; "
                                       "`signal` asks the resident driver for a "
                                       "beat; `migrate-legacy-scratch` copies the "
                                       "old checkout scratch once")
    ovsub = ov.add_subparsers(dest="overseer_cmd", required=True)
    ovsub.add_parser("status", help="the overseer pane's six-line digest: mail, sync, "
                                    "live children with log staleness, queue with "
                                    "Review pile vs cap, stale queue MCP servers, "
                                    "last beat")
    br = ovsub.add_parser("brief", help="print the one-shot overseer orientation brief "
                                        "(persona, loop skill, MCP reference, handoff)")
    br.add_argument("--harness", default="auto", choices=("auto", "agy", "claude", "devin"),
                    help="target harness (default: auto-detect from env, else agy)")
    br.add_argument("--project", type=Path, default=Path.cwd(),
                    help="repo checkout containing skills/personas (default: cwd)")
    br.add_argument("--json", action="store_true", help="emit JSON instead of markdown")
    am = ovsub.add_parser("agy-mcp", help="register (or preview) directive-queue MCP in "
                                          "~/.gemini/antigravity-cli/mcp_config.json")
    am.add_argument("--apply", action="store_true",
                    help="write the directive-queue entry (default: dry-run)")
    am.add_argument("--actor", default="",
                    help="override DQ_ACTOR (default: agy-<install-suffix>-overseer)")
    am.add_argument("--home", type=Path, default=None,
                    help="override home dir for mcp_config.json (default: ~)")
    overseer_entities.add_parsers(ovsub)
    overseer_sessions.add_parser(ovsub)


def dispatch(args) -> int:
    if args.overseer_cmd == "brief":
        from agentflow_loop import config, overseer_brief
        try:
            settings = config.load()
        except Exception:                                            # noqa: BLE001
            settings = None
        return overseer_brief.main(args, settings)
    settings = load_settings()
    if settings is None:
        return 2
    if args.overseer_cmd == "status":
        from agentflow_loop import overseer_status
        return overseer_status.main(settings)
    if args.overseer_cmd == "agy-mcp":
        from agentflow_loop import agy_setup
        return agy_setup.main(args, settings)
    if args.overseer_cmd == "sessions":
        return overseer_sessions.dispatch(args, settings)
    return overseer_entities.dispatch(args, settings)
