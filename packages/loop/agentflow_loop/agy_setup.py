"""Antigravity (`agy`) MCP onboarding and actor helpers.

Used by `agentflow overseer agy-mcp`, `agentflow overseer brief`, and `doctor.antigravity_checks()`.
Never modifies `C:/Github/AgentFlow` or other MCP server entries; writes atomically via temp file.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from agentflow_core.domain.queue_block import INSTALL_SUFFIXES
from agentflow_loop.config import REPO_ROOT

_SLUG = re.compile(r"[^a-z0-9-]+")


def _fwd(path: Path | str) -> str:
    """Forward-slash path representation for JSON MCP configs."""
    return str(path).replace("\\", "/")


def overseer_actor(harness: str, install_name: str) -> str:
    """Derive the canonical `<harness>-<suffix>-overseer` actor for an install."""
    name = (install_name or "").strip()
    suffix = INSTALL_SUFFIXES.get(name)
    if not suffix:
        suffix = _SLUG.sub("-", name.lower()).strip("-") or "local"
    return f"{harness}-{suffix}-overseer"


def agy_mcp_config_path(home: Path | None = None) -> Path:
    """Antigravity CLI's user-scope MCP config file."""
    return Path(home or Path.home()) / ".gemini" / "antigravity-cli" / "mcp_config.json"


def agy_mcp_entry(*, repo_root: Path, workspace: Path, config_path: Path,
                  state_dir: Path, actor: str) -> dict:
    """The `mcpServers.directive-queue` entry for Antigravity's `mcp_config.json`."""
    return {
        "command": _fwd(Path(repo_root) / ".venv" / "Scripts" / "python.exe"),
        "args": ["-m", "directive_queue_mcp.server"],
        "env": {
            "DQ_ACTOR": actor,
            "WORKSPACE_ROOT": _fwd(workspace),
            "AGENTFLOW_CONFIG": _fwd(config_path),
            "DISPATCH_LOG_DIR": _fwd(Path(state_dir) / "dispatch_logs"),
        },
    }


def read_agy_mcp(path: Path) -> dict | None:
    """Read `mcpServers.directive-queue` from `path`, or None if absent/unreadable."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        return None
    entry = servers.get("directive-queue")
    return entry if isinstance(entry, dict) else None


def write_agy_mcp(path: Path, entry: dict) -> dict:
    """Merge `directive-queue` into `path` without touching sibling MCP servers."""
    path = Path(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {}
    except (OSError, ValueError) as exc:
        raise ValueError(f"{path} is unreadable or invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a JSON object")
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError(f"{path}: mcpServers must be a JSON object")

    actor = str((entry.get("env") or {}).get("DQ_ACTOR") or "")
    if servers.get("directive-queue") == entry:
        return {"path": str(path), "actor": actor, "changed": False}

    servers["directive-queue"] = entry
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return {"path": str(path), "actor": actor, "changed": True}


def check_agy_mcp(home: Path | None = None) -> tuple[bool, str]:
    """Read-only informational check: is `directive-queue` registered for `agy`?"""
    path = agy_mcp_config_path(home)
    entry = read_agy_mcp(path)
    if entry is None:
        return (True, "antigravity: directive-queue MCP not registered in "
                      "~/.gemini/antigravity-cli/mcp_config.json - run "
                      "`agentflow overseer agy-mcp --apply` (read-only check)")
    actor = str((entry.get("env") or {}).get("DQ_ACTOR") or "unset")
    return (True, f"antigravity: directive-queue MCP registered (actor={actor}; read-only check)")


def main(args, settings) -> int:
    """`agentflow overseer agy-mcp [--apply] [--actor NAME] [--home DIR]`."""
    actor = (getattr(args, "actor", "") or "").strip() or overseer_actor("agy", settings.name)
    cfg_path = agy_mcp_config_path(getattr(args, "home", None))
    config_file = getattr(settings, "source", None) or (REPO_ROOT / "agentflow.toml")
    entry = agy_mcp_entry(
        repo_root=REPO_ROOT,
        workspace=settings.workspace,
        config_path=config_file,
        state_dir=settings.state_dir,
        actor=actor,
    )
    if not getattr(args, "apply", False):
        existing = read_agy_mcp(cfg_path)
        print(f"dry-run: target={cfg_path}")
        print(f"actor={actor} currently_registered={existing is not None}")
        print(json.dumps({"mcpServers": {"directive-queue": entry}}, indent=2))
        print("pass --apply to write")
        return 0
    try:
        res = write_agy_mcp(cfg_path, entry)
    except ValueError as exc:
        print(f"agy-mcp error: {exc}")
        return 1
    state = "updated" if res["changed"] else "already up to date"
    print(f"directive-queue MCP {state} at {res['path']} (actor={res['actor']})")
    return 0
