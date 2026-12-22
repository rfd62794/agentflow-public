"""`agentflow resources`: the machine resource profile's read surface -
`agentflow resources profile [--app X] [--json]` folds new samples and
prints the per-category / per-game / Chrome tables (part E of
docs/specs/2026-10-11-machine-resource-profile.md). Room for more
subcommands under the verb as later resource work lands."""

import sys
from datetime import datetime

from ._shared import load_settings

NAME = "resources"


def add_parser(sub) -> None:
    rp = sub.add_parser("resources",
                        help="machine resource profile (per-app/category "
                             "percentiles, sessions, chrome)")
    verbs = rp.add_subparsers(dest="resources_cmd", required=True)
    prof = verbs.add_parser("profile",
                            help="fold new machine samples and print the "
                                 "profile tables")
    prof.add_argument("--app", metavar="EXE", default=None,
                      help="one app by exe base name (case-insensitive)")
    prof.add_argument("--json", action="store_true",
                      help="emit the report as one JSON object")


def _profile(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import machine_profile_report as mpr
    from agentflow_loop import machine_profile_store as mps
    now = datetime.now().astimezone()
    mps.update(settings.state_dir, now)
    profile = mps.load(settings.state_dir)
    sessions = mps.read_sessions(settings.state_dir)
    if not profile.get("buckets") and not profile.get("open") \
            and not sessions:
        print("no machine samples yet - enable [profile] enabled = true "
              "and run `agentflow machine-sample --serve`")
        return 0
    app = str(args.app).lower() if args.app else None
    if app and app not in mpr.known_apps(profile, sessions):
        print(f"resources profile: unknown app {args.app!r} - no samples "
              "or sessions under that name", file=sys.stderr)
        return 1
    report = mpr.build(profile, sessions, now, app=app)
    if args.json:
        print(mpr.render_json(report))
    else:
        for line in mpr.render_text(report):
            print(line)
    return 0


def dispatch(args) -> int:
    if args.resources_cmd == "profile":
        return _profile(args)
    return 2
