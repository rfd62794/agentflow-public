"""`agentflow notify-replay`: how many [notify.ntfy] pushes a digest file would
have made - no network, nothing sent, nothing written."""

import json
import sys
from pathlib import Path

NAME = "notify-replay"


def add_parser(sub) -> None:
    p = sub.add_parser(
        "notify-replay",
        help="replay a digest file through the [notify.ntfy] filter (no network): "
             "pushes per day by kind, plus the quiet-hours and hourly-rate folds")
    p.add_argument("--digest", metavar="PATH", default=None,
                   help="the digest file to replay (default: this install's "
                        "<state_dir>/digest.md)")
    p.add_argument("--days", type=int, default=7,
                   help="calendar days ending on the newest entry (default 7)")
    p.add_argument("--send", default=None,
                   help="comma list overriding [notify.ntfy] send, e.g. urgent,blocked")
    p.add_argument("--max-per-hour", type=int, default=None,
                   help="override [notify.ntfy] max_per_hour")
    p.add_argument("--json", action="store_true", help="print the counts as JSON")


def dispatch(args) -> int:
    from dataclasses import replace

    from agentflow_loop import notify_ntfy
    settings = None
    if args.digest is None:
        from ._shared import load_settings
        settings = load_settings()
        if settings is None:
            return 2
        path = Path(settings.digest)
    else:
        path = Path(args.digest)
        try:
            from agentflow_loop import config
            settings = config.load()
        except Exception:                                       # noqa: BLE001
            settings = None          # replay a bare file with the defaults
    cfg = notify_ntfy.load_cfg(settings) if settings is not None else notify_ntfy.NtfyConfig()
    if args.send is not None:
        cfg = replace(cfg, send=tuple(k.strip().lower() for k in args.send.split(",")
                                      if k.strip()))
    if args.max_per_hour is not None:
        cfg = replace(cfg, max_per_hour=max(0, args.max_per_hour))
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"notify-replay: cannot read the digest file: {exc.strerror or exc}",
              file=sys.stderr)
        return 2
    result = notify_ntfy.replay(text, cfg, days=args.days)
    if args.json:
        print(json.dumps(result, indent=1))
    else:
        print(notify_ntfy.format_replay(result, cfg))
    return 0
