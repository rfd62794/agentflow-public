"""`agentflow verify merge-shards`: the CLI around shard_record.merge."""

import json
from types import SimpleNamespace

from directive_queue_mcp import shard_record as sr

from agentflow_loop.cli_commands import verify as verify_cmd

TREE = "d" * 40


def _rec(i, n=2, *, tree=TREE, failed=(), skipped=()):
    ids = [f"t.py::a{i}", f"t.py::b{i}"]
    return sr.build_record(
        repo="R", commit="e" * 40, tree=tree, index=i, count=n, splitter="duration",
        total=4, ids_count=2,
        counts={"passed": 2 - len(failed) - len(skipped), "failed": len(failed),
                "skipped": len(skipped)},
        failures=[{"id": f, "text": "boom"} for f in failed], skipped_ids=skipped,
        durations={x: 0.2 for x in ids}, exit_code=1 if failed else 0,
        host_name=f"box{i}")


def _args(paths, **kw):
    base = dict(branch="merge-shards", extra=[str(p) for p in paths], expect_tree=TREE,
                expect_count=None, plan="", base_record="", out="", json=False)
    base.update(kw)
    return SimpleNamespace(**base)


def _write(tmp_path, recs):
    paths = []
    for r in recs:
        p = tmp_path / f"s{r['shard']['index']}.json"
        sr.write_json(p, r)
        paths.append(p)
    return paths


def test_green_merge_writes_one_record_and_exits_zero(tmp_path, capsys):
    paths = _write(tmp_path, [_rec(0), _rec(1)])
    assert verify_cmd.merge_shards_main(_args(paths, expect_count=4)) == 0
    out = capsys.readouterr().out
    assert out.startswith("GREEN") and "box0" in out
    merged = json.loads((tmp_path / "merged-shards.json").read_text())
    assert merged["verdict"] == "GREEN" and merged["sha"] == "e" * 40
    assert merged["counts"]["passed"] == 4


def test_red_merge_prints_failing_ids_and_exits_three(tmp_path, capsys):
    paths = _write(tmp_path, [_rec(0), _rec(1, failed=["t.py::b1"])])
    assert verify_cmd.merge_shards_main(_args(paths, expect_count=4)) == 3
    out = capsys.readouterr().out
    assert out.startswith("RED") and "FAILED t.py::b1 - boom" in out


def test_wrong_tree_and_missing_shard_are_red(tmp_path, capsys):
    paths = _write(tmp_path, [_rec(0)])
    assert verify_cmd.merge_shards_main(_args(paths, expect_count=4)) == 3
    assert "shard 1/2 missing" in capsys.readouterr().out
    paths = _write(tmp_path, [_rec(0), _rec(1, tree="f" * 40)])
    assert verify_cmd.merge_shards_main(_args(paths, expect_count=4)) == 3
    assert "different trees" in capsys.readouterr().out


def test_plan_file_supplies_tree_and_expected_count(tmp_path, capsys):
    paths = _write(tmp_path, [_rec(0), _rec(1)])
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"tree": TREE, "expected_count": 5}))
    assert verify_cmd.merge_shards_main(
        _args(paths, expect_tree="", plan=str(plan))) == 3
    assert "collected 4 tests, expected 5" in capsys.readouterr().out
    plan.write_text(json.dumps({"tree": TREE, "expected_count": 4}))
    assert verify_cmd.merge_shards_main(
        _args(paths, expect_tree="", plan=str(plan))) == 0


def test_usage_errors_exit_two(tmp_path, capsys):
    assert verify_cmd.merge_shards_main(_args([])) == 2
    paths = _write(tmp_path, [_rec(0), _rec(1)])
    assert verify_cmd.merge_shards_main(_args(paths, expect_tree="")) == 2


def test_base_record_blocks_new_skips_and_globs_expand(tmp_path, capsys):
    base_paths = _write(tmp_path, [_rec(0), _rec(1)])
    base = tmp_path / "base.json"
    verify_cmd.merge_shards_main(_args(base_paths, expect_count=4, out=str(base)))
    (tmp_path / "s0.json").unlink()
    (tmp_path / "s1.json").unlink()
    _write(tmp_path, [_rec(0, skipped=["t.py::a0"]), _rec(1)])
    code = verify_cmd.merge_shards_main(
        _args([tmp_path / "s*.json"], expect_count=4, base_record=str(base)))
    assert code == 3 and "new skips" in capsys.readouterr().out


def test_merge_shards_requires_an_expected_count(tmp_path, capsys):
    paths = _write(tmp_path, [_rec(0), _rec(1)])
    assert verify_cmd.merge_shards_main(_args(paths)) == 2
    assert "--expect-count" in capsys.readouterr().out


def test_the_plan_shard_count_is_enforced(tmp_path):
    paths = _write(tmp_path, [_rec(0), _rec(1)])
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"tree": TREE, "expected_count": 4, "shards": 3}))
    assert verify_cmd.merge_shards_main(
        _args(paths, expect_tree="", plan=str(plan))) == 3
    plan.write_text(json.dumps({"tree": TREE, "expected_count": 4, "shards": 2}))
    assert verify_cmd.merge_shards_main(
        _args(paths, expect_tree="", plan=str(plan))) == 0
