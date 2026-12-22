"""directive_queue_mcp.testing_shard: the hash partition and the shard driver."""

import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

from directive_queue_mcp import shard_drive as sd
from directive_queue_mcp import testing_shard as ts

IDS = [f"pkg/tests/test_m{i % 7}.py::test_{i}" for i in range(500)]


def test_the_shards_partition_the_ids_exactly_and_stably():
    for n in (2, 3, 4, 8):
        parts = ts.partition(IDS, n)
        assert len(parts) == n
        flat = [i for p in parts for i in p]
        assert sorted(flat) == sorted(IDS) and len(flat) == len(set(flat))
        assert ts.partition(IDS, n) == parts                       # deterministic
        for p in parts:                                            # original order kept
            assert p == [i for i in IDS if i in set(p)]
        assert min(len(p) for p in parts) > 500 / n * 0.6          # roughly balanced
    assert ts.partition(IDS, 1) == [IDS]


def test_a_test_id_always_hashes_to_the_same_shard():
    assert ts.shard_of("a/test_x.py::test_y", 4) == ts.shard_of("a/test_x.py::test_y", 4)
    assert ts.shard_of("a/test_x.py::test_y", 1) == 0
    import hashlib
    d = int.from_bytes(hashlib.sha256(b"a/test_x.py::test_y").digest()[:8], "big")
    assert ts.shard_of("a/test_x.py::test_y", 5) == d % 5


def test_one_claim_per_shard(tmp_path):
    assert ts.claim(tmp_path, 0) is True
    assert ts.claim(tmp_path, 0) is False                          # a peer driver loses
    assert ts.claim(tmp_path, 1) is True


def test_a_stale_claim_is_reclaimable(tmp_path):
    assert ts.claim(tmp_path, 0) is True
    old = time.time() - ts._CLAIM_STALE_AFTER_S - 5
    os.utime(tmp_path / "shard-0.claim", (old, old))
    assert ts.claim(tmp_path, 0) is True                           # a killed driver does not wedge


def test_child_argv_drops_driver_options_and_names_the_shard():
    out = ts.child_argv(["-q", "--shards", "3", "--shard-claims=/x", "-rfEs", "pkg"], 2, "r.json")
    assert out == ["-q", "--shards", "3", "-rfEs", "pkg",
                   "--shard-index", "2", "--shard-report", "r.json"]


def test_child_argv_pins_the_drivers_rootdir_over_any_inherited_one():
    out = ts.child_argv(["-q", "--rootdir", "/elsewhere", "--rootdir=/elsewhere2"],
                        0, "r.json", rootdir="/driver/root")
    assert "--rootdir" not in out and "--rootdir=/elsewhere2" not in out
    assert "--rootdir=/driver/root" in out


def test_a_shard_child_cannot_inherit_the_drivers_parallelism():
    args = ["-q", "-n", "6", "--dist", "load", "--numprocesses=3",
            "--basetemp", "C:/tmp/pt", "--shards", "3"]
    out = ts.child_argv(args, 1, "r.json")
    assert "-n" not in out and "--dist" not in out and "--numprocesses=3" not in out
    assert "--basetemp=C:/tmp/pt-shard-1" in out
    env = ts.child_env({"PYTEST_ADDOPTS": "--basetemp=C:/tmp/pt -n 6 --timeout=300"}, 1)
    addopts = env["PYTEST_ADDOPTS"].split()
    assert addopts == ["--basetemp=C:/tmp/pt-shard-1", "--timeout=300"]
    assert ts.scrub_parallel_addopts("--dist load -nauto", 0) == ""


def test_the_summary_spells_out_every_count_and_the_worst_exit_wins():
    from agentflow_loop.verify_recipe import counts_of
    recs = [{"passed": 3, "failed": 1, "skipped": 1, "deselected": 2, "exit": 1},
            {"passed": 4, "deselected": 2, "exit": 0}]
    line = ts.summary_line(recs, 2, 1.5)
    noisy = "== 1 failed, 3 passed in 1s ==\n== 4 passed in 1s ==\n" + line
    assert counts_of(noisy) == {"passed": 7, "failed": 1, "skipped": 1, "error": 0}
    assert "2 deselected" in line and "(2 shards)" in line
    assert ts.exit_code(recs) == 1
    assert ts.exit_code([{"exit": 0}, {"exit": 5}]) == 0           # an empty shard is fine
    assert ts.exit_code([{"exit": 5}, {"exit": 5}]) == 5
    assert ts.exit_code([{"exit": 0}, {}]) == 3                    # a lost record is an error


def test_the_collected_counts_must_partition_one_total():
    good = [{"total": 14, "collected": 5}, {"total": 14, "collected": 9}]
    assert ts.counts_consistent(good)
    assert not ts.counts_consistent([{"total": 14, "collected": 5},
                                     {"total": 15, "collected": 9}])   # drift
    assert not ts.counts_consistent([{"total": 14, "collected": 5},
                                     {"collected": 9}])               # no total
    assert not ts.counts_consistent([{"total": 14, "collected": 5}])  # sum 5 != 14
    assert not ts.counts_consistent([{"total": 14, "collected": 20}])
    assert not ts.counts_consistent([])


def test_a_reused_claims_dir_is_rebound_to_the_tree(tmp_path, monkeypatch):
    monkeypatch.setattr(sd, "_worktree_tree", lambda cwd: f"tree-{cwd}")
    claims = tmp_path / "claims"
    claims.mkdir()
    (claims / "shard-0.json").write_text("{}")
    sd._bind_claims(claims, "A")
    assert (claims / "tree").read_text() == "tree-A"
    assert not (claims / "shard-0.json").exists()          # first bind clears strays
    (claims / "shard-0.json").write_text("{}")
    sd._bind_claims(claims, "A")                            # same tree: results kept
    assert (claims / "shard-0.json").exists()
    sd._bind_claims(claims, "B")                            # a new tree re-derives them
    assert not (claims / "shard-0.json").exists()
    assert (claims / "tree").read_text() == "tree-B"


def _project(tmp_path):
    tmp_path.mkdir(parents=True)
    (tmp_path / "pytest.ini").write_text("[pytest]\nmarkers =\n    slow: x\n")
    body = "\n".join(f"def test_{i}():\n    assert {i} >= 0\n" for i in range(12))
    body += textwrap.dedent("""
        import pytest
        @pytest.mark.skip(reason="baseline skip")  # allow-skip: synthetic fixture test, proves shard skip counts
        def test_skipped():
            pass
        @pytest.mark.slow
        def test_deselected_by_marker():
            pass
        def test_fails():
            assert 1 == 2
    """)
    (tmp_path / "test_many.py").write_text(body)
    return tmp_path


def _pytest(cwd, *args, extra_env=None):
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
    env.update(extra_env or {})
    return subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider",
                           "-p", "directive_queue_mcp.testing_shard", *args],
                          cwd=cwd, capture_output=True, text=True, env=env, timeout=300,
                          check=False)


def _ids(out):
    return {ln.strip() for ln in out.splitlines() if "::" in ln and not ln.startswith(" ")}


def test_the_driver_runs_every_test_once_across_the_shards(tmp_path):
    proj = _project(tmp_path / "p")
    whole = _ids(_pytest(proj, "-q", "--collect-only", "-m", "not slow").stdout)
    assert len(whole) == 14
    union = []
    for i in range(3):
        union += _ids(_pytest(proj, "-q", "--collect-only", "-m", "not slow",
                              "--shards", "3", "--shard-index", str(i)).stdout)
    assert sorted(union) == sorted(whole)                          # exact partition
    res = _pytest(proj, "-q", "-rfEs", "-m", "not slow", "--shards", "3")
    assert res.returncode == 1, res.stdout + res.stderr
    last = res.stdout.strip().splitlines()[-1]
    assert "1 failed, 12 passed, 1 skipped, 0 error" in last, res.stdout
    assert "1 deselected" in last and "(3 shards)" in last
    assert "FAILED test_many.py::test_fails" in res.stdout


def test_a_count_mismatch_fails_the_driver_run(tmp_path):
    """The failing path end to end: finished shard results are reused, and a
    shard whose counts do not partition the suite total fails the driver -
    not just the counts_consistent helper."""
    proj = _project(tmp_path / "p")
    claims = tmp_path / "claims"
    args = ("-q", "-m", "not slow", "-k", "not test_fails",
            "--shards", "2", "--shard-claims", str(claims))
    first = _pytest(proj, *args)
    assert first.returncode == 0, first.stdout + first.stderr
    reuse = _pytest(proj, *args)                      # finished shards are reusable
    assert reuse.returncode == 0, reuse.stdout
    res = claims / "shard-0.json"
    rec = json.loads(res.read_text(encoding="utf-8"))
    rec["total"] = int(rec["total"]) + 1              # this shard saw a different set
    res.write_text(json.dumps(rec), encoding="utf-8")
    bad = _pytest(proj, *args)
    assert bad.returncode == 1, bad.stdout + bad.stderr
    assert "do not partition" in bad.stdout


def test_a_parallel_parent_addopts_does_not_fan_out_shard_children(tmp_path):
    proj = _project(tmp_path / "p")
    res = _pytest(proj, "-q", "-m", "not slow", "--shards", "2",
                  extra_env={"PYTEST_ADDOPTS": "-n 3"})
    assert res.returncode == 1, res.stdout + res.stderr
    assert "created:" not in res.stdout
    assert "(2 shards)" in res.stdout


def test_a_single_shard_or_no_flag_is_the_plain_run(tmp_path):
    proj = _project(tmp_path / "p")
    res = _pytest(proj, "-q", "-m", "not slow", "--shards", "1")
    assert res.returncode == 1 and "shards:" not in res.stdout
    assert "1 failed, 12 passed, 1 skipped" in res.stdout


# ---- duration split, the shard record, the merged record, cross-host plans ----

def _durations(proj, ids):
    """A pytest-split style file: the first test is 'slow', the rest cheap."""
    data = {i: (9.0 if k == 0 else 0.1) for k, i in enumerate(sorted(ids))}
    f = proj / ".test_durations"
    f.write_text(json.dumps(data))
    return f


def test_the_driver_uses_the_duration_split_and_writes_one_merged_record(tmp_path):
    proj = _project(tmp_path / "p")
    ids = _ids(_pytest(proj, "-q", "--collect-only", "-m", "not slow", "-k",
                       "not test_fails").stdout)
    _durations(proj, ids)
    claims = tmp_path / "claims"
    res = _pytest(proj, "-q", "-m", "not slow", "-k", "not test_fails", "--shards", "3",
                  "--shard-durations", ".test_durations", "--shard-claims", str(claims))
    assert res.returncode == 0, res.stdout + res.stderr
    merged = json.loads((claims / "merged.json").read_text())
    assert merged["verdict"] == "GREEN" and merged["splitter"] == "duration"
    assert merged["collected"] == len(ids) == merged["expected_count"]
    assert merged["counts"]["passed"] + merged["counts"]["skipped"] == len(ids)
    heavy = min(ids)
    shard_of_heavy = [json.loads((claims / f"shard-{i}.record.json").read_text())
                      for i in range(3)]
    sizes = sorted(r["test_ids_count"] for r in shard_of_heavy)
    assert sizes[0] == 1                       # the 9s test sits alone on its shard
    assert any(heavy in r["durations"] and r["test_ids_count"] == 1
               for r in shard_of_heavy)
    assert merged["shards"] == 3 and "merged record GREEN" in res.stdout


def test_a_missing_durations_file_falls_back_to_the_hash_split(tmp_path):
    proj = _project(tmp_path / "p")
    claims = tmp_path / "claims"
    res = _pytest(proj, "-q", "-m", "not slow", "-k", "not test_fails", "--shards", "2",
                  "--shard-durations", "nope.json", "--shard-claims", str(claims))
    assert res.returncode == 0, res.stdout + res.stderr
    assert json.loads((claims / "merged.json").read_text())["splitter"] == "hash"


def test_a_green_run_refreshes_the_durations_file_only_when_asked(tmp_path):
    proj = _project(tmp_path / "p")
    f = proj / ".test_durations"
    f.write_text(json.dumps({"stale.py::gone": 5.0}))
    args = ("-q", "-m", "not slow", "-k", "not test_fails", "--shards", "2",
            "--shard-durations", ".test_durations")
    assert _pytest(proj, *args).returncode == 0
    assert "stale.py::gone" in json.loads(f.read_text())        # not asked: untouched
    assert _pytest(proj, *args, "--shard-store-durations").returncode == 0
    fresh = json.loads(f.read_text())
    assert "stale.py::gone" not in fresh and any("test_many.py::" in k for k in fresh)


def test_records_from_separate_children_merge_like_separate_machines(tmp_path):
    """Shards run as independent children (as on three hosts), each with its
    own record file; merge-time needs nothing else."""
    from directive_queue_mcp import shard_record as sr
    proj = _project(tmp_path / "p")
    paths = []
    for i in range(3):
        out = tmp_path / f"host{i}.json"
        r = _pytest(proj, "-q", "-m", "not slow", "-k", "not test_fails",
                    "--shards", "3", "--shard-index", str(i), "--shard-record", str(out))
        assert r.returncode == 0, r.stdout + r.stderr
        paths.append(out)
    recs, problems = sr.load_records(paths)
    m = sr.merge(recs, problems=problems, require_tree=False, expect_count=13,
                 expect_shards=3)
    assert m["verdict"] == "GREEN" and m["collected"] == 13
    m = sr.merge(recs[:2], problems=problems, require_tree=False, expect_count=13)
    assert m["verdict"] == "RED" and "shard 2/3 missing" in m["reasons"]


def test_failing_ids_and_text_reach_the_merged_record(tmp_path):
    proj = _project(tmp_path / "p")
    claims = tmp_path / "claims"
    res = _pytest(proj, "-q", "-m", "not slow", "--shards", "2",
                  "--shard-claims", str(claims))
    assert res.returncode == 1
    merged = json.loads((claims / "merged.json").read_text())
    assert merged["verdict"] == "RED"
    f = merged["failures"][0]
    assert f["id"] == "test_many.py::test_fails" and "assert 1 == 2" in f["text"]


def test_a_plan_makes_the_driver_run_only_its_hosts_shards(tmp_path):
    import socket
    proj = _project(tmp_path / "p")
    claims = tmp_path / "claims"
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"shards": 3, "assign": {
        socket.gethostname(): [0, 2], "other-box": [1]}}))
    res = _pytest(proj, "-q", "-m", "not slow", "-k", "not test_fails", "--shards", "3",
                  "--rootdir", str(proj), "--shard-plan", str(plan),
                  "--shard-claims", str(claims))
    assert res.returncode == 0, res.stdout + res.stderr
    assert (claims / "shard-0.json").exists() and (claims / "shard-2.json").exists()
    assert not (claims / "shard-1.json").exists()
    assert "belong to other hosts" in res.stdout and not (claims / "merged.json").exists()
    # the other host's record lands in the dir -> the next driver pass merges
    # a hand-run child pins --rootdir (an existing option value would otherwise
    # be probed as a path and shift the node ids)
    other = _pytest(proj, "-q", "-m", "not slow", "-k", "not test_fails", "--shards", "3",
                    "--shard-index", "1", "--rootdir", str(proj),
                    "--shard-report", str(claims / "shard-1.json"),
                    "--shard-record", str(claims / "shard-1.record.json"))
    assert other.returncode == 0
    again = _pytest(proj, "-q", "-m", "not slow", "-k", "not test_fails", "--shards", "3",
                    "--rootdir", str(proj), "--shard-plan", str(plan),
                  "--shard-claims", str(claims))
    assert again.returncode == 0 and "merged record GREEN" in again.stdout, again.stdout


def test_a_real_sharded_run_with_skips_and_xfails_merges_green(tmp_path):
    """The driver finds the expected count itself (collection-only pass) and a
    legit run with skips, xfails and xpasses still merges GREEN."""
    proj = tmp_path / "p"
    proj.mkdir()
    # the child project's source lives in a data file: its skip/xfail markers are
    # the thing under test, not skips of this test
    body = (Path(__file__).parent / "fixtures" / "shard_skip_xfail_child.txt").read_text(encoding="utf-8")
    (proj / "test_a.py").write_text(body)
    (proj / "test_b.py").write_text(body)
    claims = tmp_path / "claims"
    res = _pytest(proj, "-q", "--shards", "3", "--rootdir", str(proj),
                  "--shard-claims", str(claims))
    assert res.returncode == 0, res.stdout + res.stderr
    m = json.loads((claims / "merged.json").read_text())
    assert m["verdict"] == "GREEN", m["reasons"]
    assert m["expected_count"] == 18 and m["expected_source"] == "expected"
    assert m["counts"]["skipped"] == 2 and m["counts"]["xfailed"] == 2
