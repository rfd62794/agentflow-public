"""`agentflow version`: print the VERSION file's release version."""

NAME = "version"


def add_parser(sub) -> None:
    sub.add_parser("version", help="print the VERSION file's release version")


def dispatch(args) -> int:
    # Settings-free like verify: a checkout is all they need.
    from agentflow_loop import release
    return release.version()
