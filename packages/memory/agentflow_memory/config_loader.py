"""Config loading for agentflow-memory.

Two sources, both optional:
- `load_config(path)` reads the legacy YAML shape ({layers: {name: ...}}) — kept
  for the helpers' tests and for anyone holding such a file.
- `service_config(path?)` resolves the RUNNING service's config from the
  install's agentflow.toml: the `[memory]` section (db, port, bind, layers,
  sse, mcp, log_file) plus `[install] state_dir` for defaults. With no config file
  at all it falls back to cwd-relative defaults — the old standalone behavior.

If the layers section is absent, the helpers degrade gracefully:
- load_layers returns an empty dict (free-form mode)
- is_known_layer always returns True (no restriction)
"""
import logging
import os
import tomllib
from pathlib import Path
from typing import Optional

import yaml

logger = logging.getLogger("rfd_memory")

DEFAULT_CONFIG_PATH = Path(__file__).parent.parent / "memory_config.yaml"

# The install's default layers when [memory] names none. Descriptions are what
# memory_layers() hands an agent deciding where a fact belongs.
DEFAULT_LAYERS = {
    "trinity": "how the Trinity workspace and its machines are wired",
    "harness": "how the AgentFlow harness itself works - conventions, wiring, gotchas",
    "repos": "per-repo facts: layout, build/test commands, quirks",
    "robert": "preferences and standing instructions Robert has stated",
}


def _resolve_path(value: str, base: Path) -> str:
    """Resolve a config path value relative to a base directory, not the
    process's current working directory. An already-absolute value passes
    through unchanged."""
    p = Path(value)
    return str(p) if p.is_absolute() else str((base / p).resolve())


def _expand(value: str) -> Path:
    return Path(os.path.expandvars(str(value))).expanduser()


def load_config(path: Path = DEFAULT_CONFIG_PATH) -> dict:
    """Load memory_config.yaml. Returns empty dict if file absent or malformed.

    Never raises — returns empty dict on any error (missing file, malformed YAML).
    Logs WARNING if YAML parse fails.
    """
    if not path.exists():
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except yaml.YAMLError as e:
        logger.warning("Failed to parse config file %s: %s", path, e)
        return {}
    except Exception as e:
        logger.warning("Failed to load config file %s: %s", path, e)
        return {}


def load_layers(config: dict) -> dict[str, str]:
    """Extract layers from config.

    Returns {layer_name: description} dict.
    Returns empty dict if no layers section — free-form mode.
    """
    raw = config.get("layers", {})
    if not raw:
        return {}
    return {
        name: (entry.get("description", "") if isinstance(entry, dict) else str(entry))
        for name, entry in raw.items()
    }


def is_known_layer(layer: str, configured_layers: dict[str, str]) -> bool:
    """Returns True if layer is in configured_layers OR if no layers are configured.

    Free-form mode (empty configured_layers) always returns True.
    """
    if not configured_layers:
        return True
    return layer in configured_layers


# Defaults when [memory.scopes] is absent or incomplete. Fail-safe direction: an
# unrecognized install name gets the narrowest hold (["shared"]), never a wider one.
def _default_scopes(install_name: str) -> dict:
    name = (install_name or "").strip()
    if not name:
        return {"hold": ["shared"], "read_remote": []}
    if name == "tower-b" or name.endswith("-tower"):
        return {"hold": ["team", "shared"], "read_remote": []}
    return {"hold": ["personal", "shared"], "read_remote": ["team"]}


def service_config(config_path: Optional[Path] = None) -> dict:
    """The running service's effective config for this AgentFlow install.

    Looks at `config_path`, else AGENTFLOW_CONFIG, else agentflow.toml beside
    the checkout root. From it: [memory] db/port/bind/layers/sse/mcp/log_file,
    with [install] state_dir supplying the defaults (db -> <state_dir>/memory.db,
    log -> <state_dir>/logs/memory.log, port -> 8007, bind -> 127.0.0.1).
    Relative db/log_file values resolve against state_dir. With no config file
    at all: cwd-relative memory.db and console-only logging (log_file None).

    Returns the shape the service consumes: {db_path, log_file, mcp_port, bind,
    layers, sse, mcp, state_dir, config_path, scopes}. Never raises on a missing
    or malformed file — logs a warning and falls back to defaults.
    """
    root = Path(__file__).resolve().parents[3]
    path = Path(config_path or os.environ.get("AGENTFLOW_CONFIG")
                or root / "agentflow.toml")
    raw: dict = {}
    if path.is_file():
        try:
            raw = tomllib.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:                        # noqa: BLE001
            logger.warning("Failed to parse %s: %s", path, exc)
    install = raw.get("install") or {}
    mem = raw.get("memory") or {}

    sd = install.get("state_dir")
    state_dir = _expand(sd) if sd else Path.cwd()
    db = mem.get("db")
    db_path = state_dir / "memory.db" if not db else Path(
        _resolve_path(str(db), state_dir))
    log = mem.get("log_file")
    log_file = (state_dir / "logs" / "memory.log") if not log else Path(
        _resolve_path(str(log), state_dir))
    if not path.is_file():
        log_file = None
    port = int(mem.get("port") or 8007)
    bind = str(mem.get("bind") or "127.0.0.1")
    raw_layers = mem.get("layers") or {}
    layers = {
        name: (v.get("description", "") if isinstance(v, dict) else str(v))
        for name, v in raw_layers.items()
    } or DEFAULT_LAYERS
    install_name = str(install.get("name") or "")
    scopes_cfg = mem.get("scopes") or {}
    defaults = _default_scopes(install_name)
    scopes = {
        "hold": list(scopes_cfg.get("hold") or defaults["hold"]),
        "read_remote": list(scopes_cfg.get("read_remote") or defaults["read_remote"]),
    }
    return {
        "db_path": str(db_path),
        "log_file": str(log_file) if log_file else None,
        "mcp_port": port,
        "bind": bind,
        "layers": layers,
        "sse": str(mem.get("sse") or f"http://{bind}:{port}/sse"),
        # The Streamable HTTP endpoint beside /sse (MCP_Compat_1): same bind and
        # port, /mcp path, overridable for remote pointing like `sse`.
        "mcp": str(mem.get("mcp") or f"http://{bind}:{port}/mcp"),
        "state_dir": str(state_dir),
        "config_path": str(path),
        "scopes": scopes,
    }
