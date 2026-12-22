"""`agentflow coverage`: which projects have nothing queued - per-repo
direction, roadmap and open-directive coverage, worst gaps first."""

from ._shared import load_settings

NAME = "coverage"


def add_parser(sub) -> None:
    cov = sub.add_parser("coverage", help="which projects have nothing queued: per-repo direction, "
                                          "roadmap and open-directive coverage, worst gaps first")
    cov.add_argument("--json", action="store_true",
                     help="print the snapshot document instead of the table")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    import json
    from datetime import datetime
    from agentflow_loop import coverage
    rows = coverage.scan(settings)
    coverage.write_snapshot(rows, settings, now=datetime.now())
    if args.json:
        print(json.dumps(coverage.snapshot(rows, install=settings.name,
                                           now=datetime.now()), indent=1))
    else:
        print(coverage.render_table(rows))
    return 0
