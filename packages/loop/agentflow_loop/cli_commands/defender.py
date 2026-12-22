"""`agentflow defender fix`: add the missing Microsoft Defender path exclusions
(dry run by default; --apply asks Windows for elevation via UAC)."""

from ._shared import load_settings

NAME = "defender"


def add_parser(sub) -> None:
    dp = sub.add_parser("defender", help="Defender path exclusions: fix (dry run by default)")
    dsub = dp.add_subparsers(dest="defender_cmd", required=True)
    fx = dsub.add_parser("fix", help="list - and with --apply, add - the missing Defender "
                                     "path exclusions for AgentFlow's hot paths")
    grp = fx.add_mutually_exclusive_group()
    grp.add_argument("--apply", action="store_true",
                     help="really add them, after a y/N confirmation; shows the Windows "
                          "UAC prompt when not admin. Refused for agents / non-TTY. "
                          "Without it, a dry run that only prints")
    grp.add_argument("--remove", action="store_true",
                     help="undo: remove only the exclusions this tool recorded adding "
                          "(same gates: TTY, not dispatched, y/N, UAC)")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import defender_fix
    return defender_fix.main(settings, apply=args.apply, remove_=args.remove)
