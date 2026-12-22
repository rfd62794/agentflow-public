"""`agentflow config`: agentflow.toml maintenance - backups."""

from agentflow_loop import config

from ._shared import load_settings

NAME = "config"


def add_parser(sub) -> None:
    cfg = sub.add_parser("config", help="agentflow.toml maintenance")
    cfgsub = cfg.add_subparsers(dest="config_cmd", required=True)
    cfgsub.add_parser("backups", help="list the backup ring beside agentflow.toml, newest first")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from datetime import datetime
    found = config.backups(settings.source)
    if not found:
        print(f"no backups beside {settings.source}")
        return 0
    for p in found:
        stamp = datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        print(f"{stamp}  {p.name}")
    return 0
