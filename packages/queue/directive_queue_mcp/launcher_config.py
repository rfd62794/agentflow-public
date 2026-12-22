"""The queue-MCP launcher's [mcp] config, read straight from agentflow.toml.

Standard library only: the queue package does not import agentflow_loop's
config, and the launcher must stay thin. Split out of launcher.py; the
launcher re-exports load_mcp_config.
"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path


def _path(value: str) -> Path:
    """The same expansion agentflow_loop.config applies to install paths."""
    return Path(os.path.expandvars(value)).expanduser()


def _seconds(mcp: dict, key: str, default: float, warnings: list) -> float:
    """A [mcp] seconds value; a non-numeric one falls back to the default with
    a warning recorded - the proxy fails closed, it never dies on the config."""
    try:
        return float(mcp.get(key, default) or default)
    except (TypeError, ValueError):
        warnings.append(f"[mcp].{key} is not a number; using {default}")
        return float(default)


def load_mcp_config(config_path=None) -> dict:
    """[mcp] plus [install].state_dir from agentflow.toml, with the safe defaults."""
    path = Path(config_path or os.environ.get("AGENTFLOW_CONFIG", "")) \
        if (config_path or os.environ.get("AGENTFLOW_CONFIG")) else None
    raw = {}
    if path is not None:
        try:
            raw = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            raw = {}
    mcp = raw.get("mcp", {}) if isinstance(raw.get("mcp", {}), dict) else {}
    install = raw.get("install", {}) if isinstance(raw.get("install", {}), dict) else {}
    warnings = []
    state_dir = install.get("state_dir")
    if state_dir is not None and not isinstance(state_dir, str):
        warnings.append("[install].state_dir is not a string; ignoring it")
        state_dir = None
    return {"self_refresh": mcp.get("self_refresh") is True,
            "check_interval_s": _seconds(mcp, "check_interval_s", 60, warnings),
            "drain_timeout_s": _seconds(mcp, "drain_timeout_s", 30, warnings),
            "handshake_timeout_s": _seconds(mcp, "handshake_timeout_s", 15, warnings),
            "state_dir": str(_path(state_dir)) if state_dir else "",
            "config_path": path,
            "warnings": warnings}


def refresh_reader(config_path):
    """A zero-argument callable that re-reads [mcp].self_refresh on each call.

    The launcher calls it at every drift check, so `self_refresh = false`
    stops swaps on the next check without a reconnect (directive section 6).
    An unreadable or missing file reads as off: the proxy fails closed.
    """
    def read() -> bool:
        if config_path is None:
            return False
        return load_mcp_config(config_path)["self_refresh"]
    return read
