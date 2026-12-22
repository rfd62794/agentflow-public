"""`agentflow persona`: persona text and the lane/job persona inventory."""

import argparse
from pathlib import Path

from agentflow_loop import config

NAME = "persona"


def _scope_args(parser) -> None:
    parser.add_argument("--project", type=Path, default=Path.cwd(),
                        help="the repo whose defs/personas count (default: here)")
    parser.add_argument("--workspace", type=Path, default=None,
                        help="where the shared Agents/ home lives (default: the install's workspace)")
    parser.add_argument("--home", type=Path, default=None, help=argparse.SUPPRESS)


def _register(sub, verb: str, help_text: str) -> None:
    ps = sub.add_parser(verb, help=help_text)
    pssub = ps.add_subparsers(dest="persona_cmd")
    psshow = pssub.add_parser("show", help="the persona's resolved body text, verbatim, "
                                           "nothing else")
    psshow.add_argument("name", help="a persona's bare name, e.g. overseer")
    _scope_args(psshow)
    psinv = pssub.add_parser("inventory", help="lane/job persona coverage")
    _scope_args(psinv)


def add_parser(sub) -> None:
    _register(sub, "persona", "print a persona's resolved prompt text, or the "
                              "lane/job persona inventory when no subcommand is given")


def _catalog(args):
    from agentflow_agents import catalog
    workspace = getattr(args, "workspace", None)
    if workspace is None:
        try:
            workspace = config.load().workspace
        except Exception:                                    # noqa: BLE001
            workspace = Path(getattr(args, "project", Path.cwd())).resolve().parent
    return catalog.scan(catalog.default_roots(getattr(args, "home", None),
                                              getattr(args, "project", Path.cwd()),
                                              workspace))


def _inventory(args) -> int:
    from agentflow_loop import lane_personas
    inv = lane_personas.inventory(_catalog(args))
    print("lane/job persona inventory")
    for row in inv["lanes"]:
        type_text = row.agent_type or "-"
        persona_text = row.persona or "-"
        providers = ",".join(row.providers) or "-"
        print(f"  {row.lane}/{row.job}: type={type_text} persona={persona_text} "
              f"providers={providers} - {row.composition} ({row.spawn})")
    print("personas")
    for name, runs_on, lanes in inv["personas"]:
        lane_text = "; ".join(lanes) if lanes else "no lane"
        print(f"  {name}: runs_on={','.join(runs_on) or '-'}; {lane_text}")
    uncovered = ", ".join(inv["uncovered_types"]) or "none"
    print(f"uncovered job types: {uncovered}")
    warnings = (inv["missing_personas"] + inv["reach_warnings"]
                + inv["type_persona_drift"])
    if warnings:
        print("warnings")
        for warning in warnings:
            print(f"  {warning}")
    return 0


def dispatch(args) -> int:
    # `persona show <name>` keeps printing that persona's text. A caller that
    # builds args by hand (no persona_cmd) but names a persona means show too;
    # only bare `persona`/`personas` or `inventory` print the inventory.
    cmd = getattr(args, "persona_cmd", None)
    if cmd == "inventory" or (cmd is None and getattr(args, "name", None) is None):
        return _inventory(args)
    cat = _catalog(args)
    entry = cat.canonical("persona", args.name)
    if entry is None:
        print(f"no persona {args.name!r} in the catalog (try `agentflow capabilities list`)")
        return 2
    from agentflow_agents import catalog
    print(catalog.persona_text(entry, cat).strip())
    return 0


class _Personas:
    """`agentflow personas` - same module, its own NAME so cli.py routes it
    (the registry maps one verb to one NAME; an argparse alias broke that)."""

    NAME = "personas"

    def add_parser(self, sub) -> None:
        _register(sub, "personas", "the lane/job persona inventory: runs_on, lane reach "
                                   "and uncovered job types")

    def dispatch(self, args) -> int:
        return dispatch(args)


PERSONAS = _Personas()
