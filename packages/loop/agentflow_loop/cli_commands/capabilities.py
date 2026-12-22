"""`agentflow capabilities`: capability manifests (prompt, model, tool,
persona, agent, connector) - lint | list | dupes | drift | show | shim |
profile | resolve | preflight."""

import argparse
from pathlib import Path

from agentflow_loop import config

NAME = "capabilities"


def add_parser(sub) -> None:
    cap = sub.add_parser("capabilities", help="capability manifests (prompt, model, tool, persona, "
                                              "agent, connector)")
    capsub = cap.add_subparsers(dest="capabilities_cmd", required=True)
    cl = capsub.add_parser("lint", help="validate a manifest file or directory; exit 1 on any error")
    cl.add_argument("path")
    for verb, text in (("list", "every capability this install can see, by kind, plus problems"),
                       ("dupes", "same name, different content across scopes"),
                       ("drift", "pointer shims out of step with what they point at"),
                       ("show", "one capability: where it is installed, what it needs"),
                       ("shim", "write a pointer SKILL.md into .claude/skills, .devin/skills or .agents/skills"),
                       ("profile", "render a devin subagent profile (.devin/agents/<name>.md) "
                                   "from an agent def"),
                       ("resolve", "compose an agent: prompt x model x tools, or what is missing"),
                       ("preflight", "can this agent run on this install? names what is missing")):
        cp = capsub.add_parser(verb, help=text)
        if verb in ("show", "shim", "profile", "resolve", "preflight"):
            cp.add_argument("ref", help="<kind>/<name>, or a bare name (agents first)")
        if verb == "shim":
            cp.add_argument("--to", required=True, choices=("claude", "devin", "agy"))
        if verb == "profile":
            cp.add_argument("--machine", action="store_true",
                            help="write into the user-scope devin agents dir instead of "
                                 "the project's .devin/agents")
        cp.add_argument("--project", type=Path, default=Path.cwd(),
                        help="the repo whose .claude/.devin/.agents/.windsurf dirs count (default: here)")
        cp.add_argument("--workspace", type=Path, default=None,
                        help="where the shared Agents/ home lives (default: the install's workspace)")
        cp.add_argument("--home", type=Path, default=None, help=argparse.SUPPRESS)


def dispatch(args) -> int:
    # Settings-free: a manifest path is all lint needs.
    if args.capabilities_cmd == "lint":
        from agentflow_agents import specs
        return specs.main(args.path)
    from agentflow_agents import catalog
    if args.workspace is None:
        try:
            args.workspace = config.load().workspace
        except Exception:                                    # noqa: BLE001
            args.workspace = args.project.resolve().parent   # a clone beside its siblings
    return catalog.main(args)
