"""The collect-only probe in shard_drive._expected_count must never be handed
shard 0's --basetemp - neither through PYTEST_ADDOPTS nor through argv."""

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from directive_queue_mcp import shard_drive


def _config(tmp_path):
    return SimpleNamespace(
        rootpath=tmp_path,
        getoption=lambda name, default="": default,
    )


def _capture_probe(monkeypatch, tmp_path, args):
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"] = list(argv)
        seen["env"] = kw["env"]
        report = [a for a in argv if a.startswith("--shard-report=")]
        if not report:
            i = argv.index("--shard-report")
            path = argv[i + 1]
        else:
            path = report[0].split("=", 1)[1]
        Path(path).write_text(json.dumps({"total": 2}), encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(shard_drive.subprocess, "run", fake_run)
    count = shard_drive._expected_count(_config(tmp_path), args, str(tmp_path))
    return count, seen


def _has_basetemp(argv):
    return any(a == "--basetemp" or a.startswith("--basetemp=") for a in argv)


@pytest.mark.parametrize("form", ["env", "argv-eq", "argv-space"])
def test_probe_gets_no_basetemp_in_env_or_argv(monkeypatch, tmp_path, form):
    live = (tmp_path / "live").as_posix()
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    args = ["tests_queue"]
    if form == "env":
        monkeypatch.setenv("PYTEST_ADDOPTS", f"--basetemp={live} -k x")
    elif form == "argv-eq":
        args = [f"--basetemp={live}", "tests_queue"]
    else:
        args = ["--basetemp", live, "tests_queue"]
    count, seen = _capture_probe(monkeypatch, tmp_path, args)
    assert count == 2
    assert not _has_basetemp(seen["argv"]), seen["argv"]
    assert "--basetemp" not in seen["env"].get("PYTEST_ADDOPTS", "")
    assert "live" not in " ".join(seen["argv"])
    if form == "env":
        assert "-k x" in seen["env"]["PYTEST_ADDOPTS"]
