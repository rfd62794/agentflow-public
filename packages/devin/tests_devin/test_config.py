import importlib


def test_env_vars_override_every_path(monkeypatch, tmp_path):
    monkeypatch.setenv("DH_RUNS_DIR", str(tmp_path / "runs"))
    monkeypatch.setenv("DH_MAX_RESUMES", "5")
    from devin_cli_mcp import config

    importlib.reload(config)
    assert config.RUNS_DIR == tmp_path / "runs"
    assert config.MAX_RESUMES == 5
    importlib.reload(config)
