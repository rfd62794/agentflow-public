import importlib

import pytest

from devin_cli_mcp import cli


def test_status_of_an_unknown_run_exits_nonzero(capsys, tmp_path, monkeypatch):
    monkeypatch.setenv("DH_RUNS_DIR", str(tmp_path / "runs"))
    from devin_cli_mcp import config

    importlib.reload(config)
    assert cli.main(["status", "--session", "nope"]) == 1


def test_unknown_subcommand_exits_nonzero():
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["nonsense"])
    assert exit_info.value.code == 2


def test_help_exits_zero(capsys):
    assert cli.main([]) == 0
    assert "dispatch" in capsys.readouterr().out
