"""tools/shard/shard.py: the language-neutral runner and its shard record."""

import importlib.util
import json
import sys
from pathlib import Path

from directive_queue_mcp import shard_record as sr

_P = Path(__file__).resolve().parents[3] / "tools" / "shard" / "shard.py"
_spec = importlib.util.spec_from_file_location("shard_tool", _P)
shard = importlib.util.module_from_spec(_spec)
sys.modules["shard_tool"] = shard
_spec.loader.exec_module(shard)

TAP = """TAP version 13
# Subtest: outer
    ok 1 - inner one
    not ok 2 - inner two
ok 1 - alpha
not ok 2 - beta fails
  ---
  duration_ms: 0.4
  message: 'expected 1 to equal 2'
  ...
ok 3 - gamma # SKIP not today
1..3
"""

SPEC = """✔ works (1.2ms)
✖ breaks (0.9ms)
﹣ later (0.1ms)
ℹ tests 3

✖ failing tests:

test at x.test.js:3:1
✖ breaks (0.9ms)
  AssertionError: nope
"""


def test_tap_top_level_points_only_with_failure_text_and_skips():
    got = shard.parse_output(TAP)
    assert [(t["name"], t["status"]) for t in got] == [
        ("alpha", "pass"), ("beta fails", "fail"), ("gamma", "skip")]
    assert got[1]["text"] == "expected 1 to equal 2"


def test_node_spec_output_parses():
    got = shard.parse_output(SPEC)
    assert [(t["name"], t["status"]) for t in got] == [
        ("works", "pass"), ("breaks", "fail"), ("later", "skip")]
    assert "AssertionError" in got[1]["text"]


def test_split_prefers_durations_and_falls_back_to_hash():
    files = [f"t{i}.sh" for i in range(8)]
    d = {"t0.sh": 10.0, **{f"t{i}.sh": 1.0 for i in range(1, 8)}}
    how, a = shard.split(files, 2, d)
    assert how == "duration" and set(a) == set(files)
    load = [sum(d[f] for f in files if a[f] == k) for k in (0, 1)]
    assert load == [10.0, 7.0] or load == [7.0, 10.0]
    how, a = shard.split(files, 2, {})
    assert how == "hash" and all(a[f] == shard.hash_shard(f, 2) for f in files)


def _tests(tmp_path):
    (tmp_path / "ok.py").write_text("print('TAP version 13'); print('ok 1 - fine')\n")
    (tmp_path / "bad.py").write_text(
        "print('not ok 1 - broke'); print('  ---'); print(\"  message: 'kaput'\")"
        "; print('  ...'); raise SystemExit(1)\n")
    (tmp_path / "silent.py").write_text("raise SystemExit(3)\n")
    (tmp_path / "skip.py").write_text("print('ok 1 - s # SKIP why')\n")
    return ["bad.py", "ok.py", "silent.py", "skip.py"]


def _run(tmp_path, i, n, files, **kw):
    out = tmp_path / f"rec{i}.json"
    argv = ["run", "--index", str(i), "--count", str(n), "--cwd", str(tmp_path),
            "--cmd", f"{sys.executable} {{file}}", "--record", str(out),
            "--repo", "ElderIchor", "--tree", "9" * 40, "--commit", "8" * 40, *files]
    for k, v in kw.items():
        argv += [f"--{k.replace('_', '-')}", str(v)]
    return shard.main(argv), out


def test_every_shard_runs_its_files_and_the_records_merge_green_or_red(tmp_path, capsys):
    files = _tests(tmp_path)
    recs = []
    for i in range(2):
        code, out = _run(tmp_path, i, 2, files)
        recs.append(json.loads(out.read_text()))
    assert sum(r["test_ids_count"] for r in recs) == 4 and recs[0]["total"] == 4
    merged = sr.merge(recs, expect_tree="9" * 40, expect_count=4)
    assert merged["verdict"] == "RED"
    ids = {f["id"]: f["text"] for f in merged["failures"]}
    assert ids["bad.py::broke"] == "kaput"                       # TAP message kept
    assert "silent.py::silent.py" in ids and "exit 3" in ids["silent.py::silent.py"]
    assert merged["counts"]["skipped"] == 1 and merged["counts"]["passed"] == 1
    assert "FAILED bad.py::broke - kaput" in capsys.readouterr().out


def test_green_shards_from_the_runner_merge_green(tmp_path):
    files = ["ok.py", "skip.py"]
    _tests(tmp_path)
    recs = []
    for i in range(2):
        code, out = _run(tmp_path, i, 2, files)
        assert code == 0
        recs.append(json.loads(out.read_text()))
    m = sr.merge(recs, expect_tree="9" * 40, expect_count=2)
    assert m["verdict"] == "GREEN" and m["counts"]["passed"] == 1
    assert recs[0]["runner"] == "tools/shard" and recs[0]["schema"] == sr.SCHEMA
    assert m["commit"] == "8" * 40


def test_a_command_keeps_windows_paths_and_quoted_spaces():
    win = shard.split_cmd(r'"C:\Program Files\py\python.exe" -m x C:\t\{file}', windows=True)
    assert win == [r"C:\Program Files\py\python.exe", "-m", "x", r"C:\t\{file}"]
    assert shard.split_cmd(r"node --test a\ b '#c'", windows=False) == \
        ["node", "--test", "a b", "#c"]


def test_durations_file_switches_the_runner_to_the_duration_split(tmp_path):
    files = _tests(tmp_path)
    dur = tmp_path / "durs.json"
    dur.write_text(json.dumps({"bad.py": 9, "ok.py": 1, "silent.py": 1, "skip.py": 1}))
    _, out = _run(tmp_path, 0, 2, files, durations=dur)
    r = json.loads(out.read_text())
    assert r["splitter"] == "duration" and len(r["durations_sha"]) == 64


def test_plan_lists_the_files_per_shard(tmp_path, capsys):
    files = _tests(tmp_path)
    assert shard.main(["plan", "--count", "2", "--cwd", str(tmp_path),
                       "--tree", "7" * 40, *files]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["expected_count"] == 4 and plan["tree"] == "7" * 40
    assert sorted(f for v in plan["files"].values() for f in v) == sorted(files)


def test_bad_index_and_no_files_exit_two(tmp_path):
    assert shard.main(["run", "--index", "2", "--count", "2", "--record",
                       str(tmp_path / "r.json"), "a.py"]) == 2
    assert shard.main(["run", "--index", "0", "--count", "2", "--record",
                       str(tmp_path / "r.json")]) == 2


NODE_TAP = """TAP version 13
# Subtest: breaks
not ok 2 - breaks
  ---
  duration_ms: 0.9
  type: 'test'
  failureType: 'testCodeFailure'
  error: |-
    Expected values to be strictly equal:

    1 !== 2

  code: 'ERR_ASSERTION'
  stack: |-
    TestContext.<anonymous> (/x/a.test.js:3:28)
  ...
1..2
"""


def test_node_tap_block_scalar_error_is_the_failure_text():
    got = shard.parse_output(NODE_TAP)
    assert got == [{"name": "breaks", "status": "fail",
                    "text": "Expected values to be strictly equal: 1 !== 2"}]


def test_runner_counts_sum_to_test_ids_count_and_exit_is_0_or_1(tmp_path):
    files = _tests(tmp_path)
    for i in range(2):
        code, out = _run(tmp_path, i, 2, files)
        r = json.loads(out.read_text())
        assert sum(r["counts"].values()) == r["test_ids_count"]
        assert code in (0, 1) and code == r["exit"]
