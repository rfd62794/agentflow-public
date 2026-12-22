"""`agentflow release <x.y.z>`: bump VERSION, prepend CHANGELOG.md, commit and
tag - never pushes."""

NAME = "release"


def add_parser(sub) -> None:
    rel = sub.add_parser("release", help="cut release <x.y.z>: bump VERSION, prepend "
                                         "CHANGELOG.md, commit and tag v<x.y.z> - never pushes")
    rel.add_argument("version", metavar="x.y.z", help="the release version")


def dispatch(args) -> int:
    # Settings-free like verify: a checkout is all they need.
    from agentflow_loop import release
    return release.main(args)
