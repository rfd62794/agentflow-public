"""Tests for config_loader — optional layers section parsing."""
from pathlib import Path

import pytest

from agentflow_memory.config_loader import (
    load_config, load_layers, is_known_layer, service_config, DEFAULT_LAYERS,
    _default_scopes,
)

pytestmark = pytest.mark.anyio


def test_load_layers_returns_dict():
    """Config with layers section → correct dict returned"""
    config = {
        "layers": {
            "personal": {"description": "Personal context"},
            "business": {"description": "Business context"},
        }
    }
    result = load_layers(config)
    assert result == {
        "personal": "Personal context",
        "business": "Business context",
    }


def test_load_layers_empty_when_absent():
    """Config without layers → empty dict"""
    config = {"mcp_port": 8007, "db_path": "memory.db"}
    result = load_layers(config)
    assert result == {}


def test_load_config_returns_empty_on_missing_file(tmp_path):
    """Missing file → empty dict, no raise"""
    result = load_config(tmp_path / "nonexistent.yaml")
    assert result == {}


def test_is_known_layer_true_when_no_config():
    """Empty configured_layers → always True (free-form mode)"""
    assert is_known_layer("anything", {}) is True
    assert is_known_layer("personal", {}) is True
    assert is_known_layer("totally_made_up", {}) is True


def test_is_known_layer_true_for_known():
    """Known layer → True"""
    layers = {"personal": "desc", "business": "desc"}
    assert is_known_layer("personal", layers) is True
    assert is_known_layer("business", layers) is True


def test_is_known_layer_false_for_unknown():
    """Unknown layer with config present → False"""
    layers = {"personal": "desc", "business": "desc"}
    assert is_known_layer("unknown_layer", layers) is False
    assert is_known_layer("", layers) is False


# ---------------------------------------------------------------------------
# service_config — the running service's view of the install's agentflow.toml
# ---------------------------------------------------------------------------

def _write_toml(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    return path


def test_service_config_resolves_memory_section(tmp_path):
    """[install] state_dir + [memory] keys all resolve through."""
    toml = _write_toml(tmp_path / "agentflow.toml", f'''
[install]
state_dir = "{tmp_path.as_posix()}/state"

[memory]
db = "mem.db"
port = 8017
bind = "0.0.0.0"
''')
    cfg = service_config(toml)
    assert cfg["db_path"] == str((tmp_path / "state" / "mem.db").resolve())
    assert cfg["mcp_port"] == 8017
    assert cfg["bind"] == "0.0.0.0"
    assert cfg["sse"] == "http://0.0.0.0:8017/sse"
    assert cfg["layers"] == DEFAULT_LAYERS
    assert cfg["log_file"].endswith("memory.log")


def test_service_config_defaults_without_memory_section(tmp_path):
    """A toml with no [memory] gets state_dir-derived defaults."""
    toml = _write_toml(tmp_path / "agentflow.toml", f'''
[install]
state_dir = "{tmp_path.as_posix()}/state"
''')
    cfg = service_config(toml)
    assert cfg["db_path"] == str(tmp_path / "state" / "memory.db")
    assert cfg["mcp_port"] == 8007
    assert cfg["bind"] == "127.0.0.1"
    assert cfg["log_file"] == str(tmp_path / "state" / "logs" / "memory.log")


def test_service_config_mcp_url_defaults_and_honours_override(tmp_path):
    """[memory] mcp defaults to http://<bind>:<port>/mcp beside sse; an explicit
    key wins (remote pointing), and a missing file falls back to the loopback
    default like every other service key (MCP_Compat_1)."""
    toml = _write_toml(tmp_path / "agentflow.toml", f'''
[install]
state_dir = "{tmp_path.as_posix()}/state"

[memory]
port = 8017
bind = "0.0.0.0"
''')
    cfg = service_config(toml)
    assert cfg["mcp"] == "http://0.0.0.0:8017/mcp"
    assert cfg["sse"] == "http://0.0.0.0:8017/sse"

    toml = _write_toml(tmp_path / "agentflow.toml", f'''
[install]
state_dir = "{tmp_path.as_posix()}/state"

[memory]
mcp = "http://tower:8007/mcp"
''')
    assert service_config(toml)["mcp"] == "http://tower:8007/mcp"

    cfg = service_config(tmp_path / "does_not_exist.toml")
    assert cfg["mcp"] == "http://127.0.0.1:8007/mcp"


def test_service_config_custom_layers(tmp_path):
    """[memory.layers] name = description becomes {name: description}."""
    toml = _write_toml(tmp_path / "agentflow.toml", f'''
[install]
state_dir = "{tmp_path.as_posix()}/state"

[memory.layers]
repos = "per-repo facts"
''')
    cfg = service_config(toml)
    assert cfg["layers"] == {"repos": "per-repo facts"}


def test_service_config_missing_file_console_only(tmp_path):
    """No config file at all → cwd-relative db, log_file None (console-only)."""
    cfg = service_config(tmp_path / "does_not_exist.toml")
    assert cfg["log_file"] is None
    assert cfg["mcp_port"] == 8007
    assert cfg["bind"] == "127.0.0.1"
    assert cfg["layers"] == DEFAULT_LAYERS
    assert Path(cfg["db_path"]).name == "memory.db"


def test_service_config_malformed_toml_falls_back(tmp_path):
    """A malformed toml logs a warning and yields defaults, never raises."""
    toml = _write_toml(tmp_path / "agentflow.toml", "this is not [valid toml")
    cfg = service_config(toml)
    assert cfg["mcp_port"] == 8007
    assert cfg["layers"] == DEFAULT_LAYERS


# ---------------------------------------------------------------------------
# [memory.scopes] — hold/read_remote defaults by install-name pattern
# ---------------------------------------------------------------------------

def test_default_scopes_tower_b():
    """Exact name 'tower-b' -> shared-side hold, no read_remote."""
    assert _default_scopes("tower-b") == {"hold": ["team", "shared"], "read_remote": []}


def test_default_scopes_tower_suffix():
    """Any '-tower'-suffixed install name gets the same shared-side default."""
    assert _default_scopes("devin-tower") == {"hold": ["team", "shared"], "read_remote": []}


def test_default_scopes_recognized_personal():
    """A non-tower, non-empty install name -> personal-side hold + read_remote team."""
    assert _default_scopes("personal-laptop") == {
        "hold": ["personal", "shared"], "read_remote": ["team"],
    }


def test_default_scopes_unrecognized_empty():
    """Empty/unrecognized install name -> narrowest hold, fail-safe."""
    assert _default_scopes("") == {"hold": ["shared"], "read_remote": []}


def test_service_config_scopes_default_from_install_name(tmp_path):
    """No [memory.scopes] block -> computed default from [install] name."""
    toml = _write_toml(tmp_path / "agentflow.toml", f'''
[install]
state_dir = "{tmp_path.as_posix()}/state"
name = "tower-b"
''')
    cfg = service_config(toml)
    assert cfg["scopes"] == {"hold": ["team", "shared"], "read_remote": []}


def test_service_config_scopes_explicit_overrides_default(tmp_path):
    """An explicit [memory.scopes] block overrides the computed default."""
    toml = _write_toml(tmp_path / "agentflow.toml", f'''
[install]
state_dir = "{tmp_path.as_posix()}/state"
name = "tower-b"

[memory.scopes]
hold = ["personal"]
read_remote = ["shared"]
''')
    cfg = service_config(toml)
    assert cfg["scopes"] == {"hold": ["personal"], "read_remote": ["shared"]}
