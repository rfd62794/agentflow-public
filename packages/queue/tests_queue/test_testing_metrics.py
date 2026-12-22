"""directive_queue_mcp.testing_metrics: opt-in process evidence for suite timings."""

import json
import os
import subprocess
import sys
from types import SimpleNamespace

from directive_queue_mcp import testing_metrics as tm


def test_role_classification_covers_serial_xdist_and_shards():
    def cfg(**kw):
        return SimpleNamespace(option=SimpleNamespace(**kw), workerinput=None)

    assert tm._role(cfg()) == "serial"
    assert tm._role(cfg(numprocesses=4)) == "xdist-controller"
    assert tm._role(cfg(shards=4)) == "shard-driver"
    assert tm._role(cfg(shards=4, shard_index=2)) == "shard-child"
    worker = cfg(numprocesses=4)
    worker.workerinput = {"workerid": "gw0"}
    assert tm._role(worker) == "xdist-worker"


def test_peak_memory_is_a_nonnegative_number():
    assert tm._peak_mb() >= 0.0


def _project(tmp_path):
    tmp_path.mkdir(parents=True)
    (tmp_path / "test_small.py").write_text(
        "def test_one():\n    assert True\n"
        "def test_two():\n    assert True\n",
        encoding="utf-8")
    return tmp_path


def _pytest(cwd, *args):
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                           "-p", "directive_queue_mcp.testing_metrics",
                           "-p", "directive_queue_mcp.testing_shard", *args],
                          cwd=cwd, capture_output=True, text=True, env=env, timeout=300)


def _records(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def test_a_serial_run_appends_one_process_metrics_line(tmp_path):
    proj = _project(tmp_path / "p")
    metrics = tmp_path / "metrics.jsonl"
    res = _pytest(proj, "--metrics-json", str(metrics))
    assert res.returncode == 0, res.stdout + res.stderr
    recs = _records(metrics)
    assert len(recs) == 1
    rec = recs[0]
    assert rec["role"] == "serial"
    assert rec["passed"] == 2 and rec["failed"] == 0
    assert rec["collected"] == 2 and rec["exit"] == 0
    assert rec["wall_seconds"] > 0 and rec["cpu_seconds"] >= 0
    assert rec["peak_mb"] > 0


def test_shard_children_and_the_driver_each_append_their_own_line(tmp_path):
    proj = _project(tmp_path / "p")
    metrics = tmp_path / "metrics.jsonl"
    res = _pytest(proj, "--metrics-json", str(metrics), "--shards", "3")
    assert res.returncode == 0, res.stdout + res.stderr
    recs = _records(metrics)
    roles = sorted(rec["role"] for rec in recs)
    assert roles == ["shard-child", "shard-child", "shard-child"]
    assert sum(rec["passed"] for rec in recs if rec["role"] == "shard-child") == 2
    assert sum(rec["collected"] for rec in recs if rec["role"] == "shard-child") == 2
