"""`agentflow free-run`: the free lane's wrapper - drive Aider over [free]
code_models for one directive."""

from ._shared import load_settings

NAME = "free-run"


def add_parser(sub) -> None:
    fr = sub.add_parser("free-run", help="the free lane's wrapper: drive Aider over "
                        "[free] code_models for one directive - a dispatch launches "
                        "this into the directive's worktree (docs/free-agent.md)")
    fr.add_argument("repo")
    fr.add_argument("directive_file", metavar="directive-file")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import free_run
    return free_run.main(settings, args)
