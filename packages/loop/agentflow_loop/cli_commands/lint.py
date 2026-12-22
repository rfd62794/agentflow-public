"""`agentflow lint`: deterministic checks on a directive's own text and queue
block."""

from ._shared import load_settings

NAME = "lint"


def add_parser(sub) -> None:
    li = sub.add_parser("lint", help="deterministic checks on a directive's own text and "
                                    "queue block: Status/assignee validity, dependency and "
                                    "branch staleness, cited paths, secrets, protected targets")
    li.add_argument("target", nargs="?",
                    help="a directive path, or a filename found in the repo's docs/directives; "
                         "omit with --all")
    li.add_argument("--all", action="store_true",
                    help="lint every directive in the workspace (protected repos are never read)")
    li.add_argument("--repo",
                    help="with a bare filename, which repo it lives in (default: the current repo)")
    li.add_argument("--json", action="store_true",
                    help="machine-readable output — the shape the daily report reads")
    li.add_argument("--dispatch", action="store_true",
                    help="dispatch dry-run checks: allow-list, base test command, base paths")
    li.add_argument("--new-only", action="store_true",
                    help="report and fail only findings not in docs/lint-baseline.json")
    li.add_argument("--update-baseline", action="store_true",
                    help="with --all: rewrite docs/lint-baseline.json (shrink-only by default)")
    li.add_argument("--allow-add", action="store_true",
                    help="let --update-baseline record new warning fingerprints")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import directive_lint
    return directive_lint.main(settings, args)
