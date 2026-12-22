"""`agentflow antigravity-run`: the antigravity lane's wrapper - drive agy in
print mode for one directive."""

from ._shared import load_settings

NAME = "antigravity-run"


def add_parser(sub) -> None:
    ar = sub.add_parser("antigravity-run", help="the antigravity lane's wrapper: drive agy in "
                        "print mode for one directive - a dispatch launches this into the "
                        "directive's worktree")
    ar.add_argument("repo")
    ar.add_argument("directive_file", metavar="directive-file")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import antigravity_run
    return antigravity_run.main(settings, args)
