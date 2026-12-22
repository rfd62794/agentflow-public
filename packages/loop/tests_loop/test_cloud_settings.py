"""[cloud_agents] settings: all-off defaults, wrong-type warnings, the strict
near-typo error, and the example file's commented block loading clean."""

import re
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import config
from agentflow_loop.cloud_agents.settings import load

GOOD = """
[install]
name = "test"
workspace = "{ws}"
state_dir = "{sd}"
[approvers]
humans = ["robert"]
[repos]
protected = ["Extra"]
[accounts.claude]
auth_method = "claude.ai"
org_id = "org-1"
[accounts.devin]
team_id = "team-1"
"""


def _write(tmp_path: Path, extra: str = "") -> Path:
    ws, sd = tmp_path / "ws", tmp_path / "state"
    ws.mkdir(exist_ok=True)
    p = tmp_path / "agentflow.toml"
    p.write_text(GOOD.format(ws=ws.as_posix(), sd=sd.as_posix()) + extra,
                 encoding="utf-8")
    return p


def test_defaults_are_all_off_and_ceilings_zero():
    cfg = load(SimpleNamespace(source=None))
    assert cfg.enabled is False and cfg.dry_run is True
    assert cfg.warnings == ()
    for caps in (cfg.devin, cfg.claude):
        assert caps.max_concurrent == 0 and caps.max_per_day == 0
    assert cfg.devin.max_quota_pct == 0 and cfg.devin.allow_overage is False
    assert cfg.devin.api_key_file == ""
    assert cfg.claude.max_window_pct == 0 and cfg.claude.reserve_pct == 25
    assert cfg.claude.mode == "" and cfg.claude.max_usd_per_day == 0


def test_wrong_types_load_safe_and_warn(tmp_path):
    cfg = load(SimpleNamespace(source=_write(tmp_path, """
[cloud_agents]
enabled = "yes"
poll_s = -5
[cloud_agents.devin]
max_concurrent = "two"
allow_overage = 1
[cloud_agents.claude]
reserve_pct = "high"
routine_token_files = ["nope"]
""")))
    assert cfg.enabled is False
    assert cfg.poll_s == 60
    assert cfg.devin.max_concurrent == 0 and cfg.devin.allow_overage is False
    assert cfg.claude.reserve_pct == 25 and cfg.claude.routine_token_files == {}
    assert len(cfg.warnings) >= 5
    assert all("cloud_agents" in w for w in cfg.warnings)


def test_unknown_key_is_a_config_error_under_strict(tmp_path):
    with pytest.raises(config.ConfigError) as err:
        config.load(_write(tmp_path, "\n[cloud_agents]\nenabeld = true\n"))
    assert "enabled" in str(err.value)


def test_max_acu_limit_knob(tmp_path):
    """[cloud_agents] max_acu_limit: default 5, the lane knob reaches
    acu_limit(), devin.max_acu_per_session wins when > 0, a bad type loads
    the default with a warning, and the strict validator takes the key."""
    cfg = load(SimpleNamespace(source=None))
    assert cfg.max_acu_limit == 5 and cfg.acu_limit() == 5
    cfg = load(SimpleNamespace(source=_write(tmp_path, """
[cloud_agents]
max_acu_limit = 3
""")))
    assert cfg.max_acu_limit == 3 and cfg.acu_limit() == 3
    cfg = load(SimpleNamespace(source=_write(tmp_path, """
[cloud_agents]
max_acu_limit = 3
[cloud_agents.devin]
max_acu_per_session = 8
""")))
    assert cfg.acu_limit() == 8
    cfg = load(SimpleNamespace(source=_write(tmp_path, """
[cloud_agents]
max_acu_limit = "five"
""")))
    assert cfg.max_acu_limit == 5 and cfg.acu_limit() == 5
    assert any("max_acu_limit" in w for w in cfg.warnings)
    # the strict config validator accepts the key (no unknown-key error)
    s = config.load(_write(tmp_path, "\n[cloud_agents]\nmax_acu_limit = 3\n"))
    assert not any("max_acu_limit" in w for w in s.config_warnings)


def test_example_block_loads_strict(tmp_path):
    example = Path(config.REPO_ROOT) / "agentflow.advanced.example.toml"
    text = example.read_text(encoding="utf-8")
    start = text.index("# [cloud_agents]")
    # Uncomment only `# [section]` and `# key = ...` lines; prose stays a comment.
    block = "\n".join(
        line[2:] if re.match(r"^# (\[|[a-z_]+\s*=)", line) else line
        for line in text[start:].splitlines())
    tomllib.loads(block)                      # the uncommented block must parse
    s = config.load(_write(tmp_path, "\n" + block + "\n"))
    assert not s.config_warnings
    assert load(s).enabled is False           # the example keeps everything off
