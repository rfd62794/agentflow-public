"""`agentflow catchup` prints what happened to Robert's work since he last
looked; `agentflow seen` moves a surface's marker. Rendering never marks."""

import json
from datetime import datetime

from ._shared import load_settings

NAME = "catchup"


def add_parser(sub) -> None:
    p = sub.add_parser("catchup", help="what happened to your work since you last looked")
    p.add_argument("--surface", choices=("cli", "phone"), default="cli")
    p.add_argument("--kind", metavar="KIND", default=None,
                   help="drill into one kind (all events since the marker)")
    p.add_argument("--json", action="store_true")
    p.add_argument("--heartbeat", action="store_true",
                   help="one quiet-beat line: alive, what is new, review pile")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import catchup, events
    events.harvest(settings)
    if args.heartbeat:
        print(catchup.heartbeat(settings.state_dir))
    elif args.kind:
        print(catchup.drilldown(settings.state_dir, args.surface, args.kind))
    else:
        s = catchup.summary(settings.state_dir, args.surface)
        print(json.dumps(s, ensure_ascii=False) if args.json else catchup.render(s))
    return 0


class _Seen:
    """`agentflow seen` - same module, its own NAME so cli.py routes it."""

    NAME = "seen"

    def add_parser(self, sub) -> None:
        se = sub.add_parser("seen", help="mark a surface as looked-at now")
        se.add_argument("--surface", choices=("cli", "phone"), required=True)

    def dispatch(self, args) -> int:
        settings = load_settings()
        if settings is None:
            return 2
        from agentflow_loop import catchup
        stamp = catchup.mark_seen(settings.state_dir, args.surface)
        print(f"seen {args.surface} {datetime.fromisoformat(stamp):%H:%M}")
        return 0


SEEN = _Seen()
