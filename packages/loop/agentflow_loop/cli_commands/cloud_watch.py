"""`agentflow cloud-watch`: one beat of the watch over claude-cloud."""

from ._shared import load_settings

NAME = "cloud-watch"


def add_parser(sub) -> None:
    cw = sub.add_parser("cloud-watch", help="one beat of the watch over claude-cloud: verify and "
                                            "merge its PRs, notice it off the tailnet, read its notes")
    cw.add_argument("--dry-run", action="store_true", help="say what the beat would do; do nothing")
    cw.add_argument("--why", action="store_true",
                    help="like --dry-run, and also say why each PR or lane was skipped")
    cw.add_argument("--repo", default=".", help="the checkout to work from (default: here)")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import cloud_watch
    return cloud_watch.main(settings, args)
