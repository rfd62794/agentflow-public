"""verify_clone_env: the verify clone's settings seed (2026-10-10's ~338
env-suspect failures - a clone has no gitignored agentflow.toml, so a
settings-resolving test inside it tripped the state_dir-outside guard)."""

import tomllib
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import config, verify_clone_env


def _settings(tmp_path, extra=""):
    """A minimal valid agentflow.toml on disk, plus the settings-shaped
    namespace env_for_clone reads (name/state_dir/source)."""
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f"""\
[install]
name = "t"
workspace = "{tmp_path.as_posix()}/ws"
state_dir = "{tmp_path.as_posix()}/sd"
[approvers]
humans = ["t"]
[accounts.claude]
auth_method = "claude.ai"
org_id = "o"
[accounts.devin]
team_id = "t"
""" + extra, encoding="utf-8")
    return SimpleNamespace(name="t", workspace=tmp_path / "ws",
                           state_dir=tmp_path / "sd", source=cfg)


def _env(settings, clone, repo="AgentFlow", sha="a" * 40, base_env=None):
    return verify_clone_env.env_for_clone(settings, clone, repo=repo, sha=sha,
                                          base_env={} if base_env is None else base_env)


def test_the_seed_toml_holds_only_what_a_settings_load_needs(tmp_path):
    settings = _settings(tmp_path, '\n[mailbox]\nhub_url = "https://hub"\n'
                                 '[dispatch]\ncheap_model = "swe-1"\n')
    env = _env(settings, tmp_path / "clone")
    toml_path = Path(env["AGENTFLOW_CONFIG"])
    assert toml_path == settings.state_dir / "verify" / "env" / \
        f"AgentFlow-{'a' * 12}.toml"
    doc = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    assert doc["install"]["name"] == "t"
    assert doc["install"]["workspace"].endswith("/ws")
    assert doc["install"]["state_dir"] == str(
        settings.state_dir / "verify" / "state" / f"AgentFlow-{'a' * 12}")
    assert doc["accounts"]["claude"]["org_id"] == "o"
    assert doc["accounts"]["devin"]["team_id"] == "t"
    assert doc["approvers"]["humans"] == ["t"]
    assert "mailbox" not in doc and "dispatch" not in doc      # never a lane a
                                                             # suite can act on


def test_the_generated_state_dir_is_created_outside_the_clone(tmp_path):
    settings = _settings(tmp_path)
    clone = tmp_path / "clone"
    clone.mkdir()
    env = _env(settings, clone, sha="b" * 40)
    doc = tomllib.loads(Path(env["AGENTFLOW_CONFIG"]).read_text(encoding="utf-8"))
    state = Path(doc["install"]["state_dir"])
    assert state.is_dir() and not any(state.iterdir())        # created, empty
    assert str(state).startswith(str(settings.state_dir))
    assert not str(state).startswith(str(clone))              # never inside it


def test_the_seed_loads_as_a_real_config(tmp_path):
    """The point of the seed: config.load() on it resolves a state_dir outside
    the clone instead of tripping the guard - the end-to-end version of the
    Tower A's fix."""
    settings = _settings(tmp_path)
    env = _env(settings, tmp_path / "clone")
    loaded = config.load(Path(env["AGENTFLOW_CONFIG"]))
    assert loaded.name == "t"
    assert str(loaded.state_dir).startswith(str(settings.state_dir))


def test_pytest_addopts_pins_a_basetemp_under_the_state_dir(tmp_path):
    settings = _settings(tmp_path)
    env = _env(settings, tmp_path / "clone", sha="c" * 40)
    want = settings.state_dir / "verify" / "state" / f"AgentFlow-{'c' * 12}" / "pytest"
    assert env["PYTEST_ADDOPTS"] == f"--basetemp={want.as_posix()}"


def test_an_existing_pytest_addopts_is_left_alone(tmp_path):
    settings = _settings(tmp_path)
    env = _env(settings, tmp_path / "clone", sha="d" * 40,
               base_env={"PYTEST_ADDOPTS": "-x --basetemp=/tmp/parent"})
    assert env["PYTEST_ADDOPTS"] == "-x --basetemp=/tmp/parent"


def test_the_models_catalog_snapshot_is_seeded_when_present(tmp_path):
    """The docs tier's lint_scope vetoes a `Model` row it cannot check - the
    generated state dir needs the install's catalog snapshot (PR #1080)."""
    settings = _settings(tmp_path)
    catalog = settings.state_dir / "models" / "models_catalog.json"
    catalog.parent.mkdir(parents=True)
    catalog.write_text('{"families": []}', encoding="utf-8")
    env = _env(settings, tmp_path / "clone", sha="1" * 40)
    state = settings.state_dir / "verify" / "state" / f"AgentFlow-{'1' * 12}"
    seeded = state / "models" / "models_catalog.json"
    assert seeded.read_text(encoding="utf-8") == '{"families": []}'


def test_no_catalog_source_leaves_the_state_dir_empty(tmp_path):
    settings = _settings(tmp_path)
    env = _env(settings, tmp_path / "clone", sha="2" * 40)
    state = settings.state_dir / "verify" / "state" / f"AgentFlow-{'2' * 12}"
    assert state.is_dir() and not any(state.iterdir())


def test_a_second_call_is_idempotent(tmp_path):
    settings = _settings(tmp_path)
    first = _env(settings, tmp_path / "clone", sha="e" * 40)
    second = _env(settings, tmp_path / "clone", sha="e" * 40)
    assert first == second
    assert Path(first["AGENTFLOW_CONFIG"]).read_text(encoding="utf-8") == \
        Path(second["AGENTFLOW_CONFIG"]).read_text(encoding="utf-8")


def test_a_non_agentflow_repo_gets_only_the_config_var(tmp_path):
    settings = _settings(tmp_path)
    env = _env(settings, tmp_path / "clone", repo="Other", sha="f" * 40,
               base_env={"K": "v"})
    assert env == {"K": "v", "AGENTFLOW_CONFIG": env["AGENTFLOW_CONFIG"]}
    assert Path(env["AGENTFLOW_CONFIG"]).is_file()          # still a real toml


def test_no_settings_no_seed(tmp_path):
    assert _env(None, tmp_path / "clone", base_env={"K": "v"}) == {"K": "v"}
