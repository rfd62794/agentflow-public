"""The shard record, the duration splitter and the merge rules
(docs/standards/test-sharding.md)."""

import json
import os
import subprocess
import sys

from directive_queue_mcp import shard_record as sr
from directive_queue_mcp import testing_shard as ts

TREE = "a" * 40


def rec(i, n=3, *, tree=TREE, total=6, ids=None, failed=(), skipped=(),
        passed=None, **kw):
    ids = ids if ids is not None else [f"t.py::t{i}a", f"t.py::t{i}b"]
    return sr.build_record(
        repo="R", commit="c" * 40, tree=tree, index=i, count=n,
        splitter=kw.get("splitter", "hash"), total=total, ids_count=len(ids),
        counts={"passed": len(ids) - len(failed) - len(skipped) if passed is None else passed,
                "failed": len(failed), "skipped": len(skipped)},
        failures=[{"id": f, "text": "assert 1 == 2"} for f in failed],
        skipped_ids=skipped, durations={x: 0.1 for x in ids},
        durations_sha=kw.get("durations_sha", ""), exit_code=1 if failed else 0,
        host_name=kw.get("host", f"h{i}"))


def three(**over):
    return [rec(i, **over) for i in range(3)]


def test_all_present_same_tree_right_count_is_green():
    m = sr.merge(three(), expect_tree=TREE, expect_count=6)
    assert m["verdict"] == "GREEN" and m["reasons"] == [] and m["safe"]
    assert m["counts"]["passed"] == 6 and m["collected"] == 6
    assert m["hosts"] == ["h0", "h1", "h2"] and m["shards_complete"]
    assert m["verify_counts"] == {"passed": 6, "failed": 0, "skipped": 0, "error": 0}


def test_a_missing_or_duplicated_shard_is_red():
    m = sr.merge(three()[:2], expect_tree=TREE, expect_count=4)
    assert m["verdict"] == "RED" and "shard 2/3 missing" in m["reasons"]
    dup = three() + [rec(1)]
    m = sr.merge(dup, expect_tree=TREE, expect_count=6)
    assert any("shard 1/3 present 2 times" in r for r in m["reasons"])


def test_a_different_tree_is_red():
    rs = three()
    rs[1] = rec(1, tree="b" * 40)
    m = sr.merge(rs, expect_tree=TREE, expect_count=6)
    assert m["verdict"] == "RED" and any("different trees" in r for r in m["reasons"])
    m = sr.merge(three(), expect_tree="c" * 40, expect_count=6)
    assert any("is not the expected" in r for r in m["reasons"])


def test_the_collected_total_must_equal_the_expected_count():
    m = sr.merge(three(), expect_tree=TREE, expect_count=7)
    assert m["verdict"] == "RED" and any("collected 6 tests, expected 7" in r
                                         for r in m["reasons"])
    m = sr.merge(three(), expect_tree=TREE)                 # agreement is no proof
    assert m["verdict"] == "RED" and m["expected_source"] == "none"


def test_failures_are_red_and_carry_ids_with_short_text():
    rs = three()
    rs[2] = rec(2, failed=["t.py::t2a"])
    m = sr.merge(rs, expect_tree=TREE, expect_count=6)
    assert m["verdict"] == "RED" and m["failures"][0]["id"] == "t.py::t2a"
    out = sr.render(m)
    assert out.startswith("RED") and "FAILED t.py::t2a - assert 1 == 2" in out


def test_a_crashed_shard_without_a_recorded_failure_is_red():
    rs = three()
    rs[0]["exit"] = 2
    m = sr.merge(rs, expect_tree=TREE, expect_count=6)
    assert m["verdict"] == "RED" and any("exited non-zero" in r for r in m["reasons"])


def test_new_skips_against_the_base_record_are_red():
    base = sr.merge(three(), expect_tree=TREE, expect_count=6)
    ok = [rec(0, skipped=["t.py::t0a"]), rec(1), rec(2)]
    base_with_skip = sr.merge(ok, expect_tree=TREE, expect_count=6)
    again = sr.merge(ok, expect_tree=TREE, expect_count=6, base=base_with_skip)
    assert again["verdict"] == "GREEN" and again["skips"] == "0 new"
    worse = [rec(0, skipped=["t.py::t0a"]), rec(1, skipped=["t.py::t1a"]), rec(2)]
    m = sr.merge(worse, expect_tree=TREE, expect_count=6, base=base_with_skip)
    assert m["verdict"] == "RED" and any("new skips" in r and "t1a" in r
                                         for r in m["reasons"])
    m = sr.merge(worse, expect_tree=TREE, expect_count=6, base=base)
    assert m["verdict"] == "RED"
    no_base = sr.merge(worse, expect_tree=TREE, expect_count=6)
    assert no_base["skips"].startswith("unchecked")


def test_mixed_splitters_and_overlapping_tests_are_red():
    rs = three()
    rs[1] = rec(1, splitter="duration", durations_sha="x")
    m = sr.merge(rs, expect_tree=TREE, expect_count=6)
    assert any("different splitters" in r for r in m["reasons"])
    rs = three()
    rs[1] = rec(1, ids=["t.py::t0a", "t.py::t1b"])
    m = sr.merge(rs, expect_tree=TREE, expect_count=6)
    assert any("more than one shard" in r for r in m["reasons"])


def test_unreadable_records_make_the_merge_red(tmp_path):
    good = tmp_path / "g.json"
    sr.write_json(good, rec(0))
    bad = tmp_path / "b.json"
    bad.write_text("{nope")
    other = tmp_path / "o.json"
    other.write_text(json.dumps({"schema": "x"}))
    recs, problems = sr.load_records([good, bad, other, tmp_path / "gone.json"])
    assert len(recs) == 1 and len(problems) == 3
    assert sr.merge(recs, expect_tree=TREE, problems=problems)["verdict"] == "RED"


def test_duration_assignment_balances_and_is_deterministic():
    ids = [f"t::{i}" for i in range(9)]
    durations = {"t::0": 10.0, **{f"t::{i}": 1.0 for i in range(1, 9)}}
    a = ts.duration_assign(ids, 3, durations)
    assert a == ts.duration_assign(list(reversed(ids)), 3, durations)
    load = [sum(durations[i] for i in ids if a[i] == k) for k in range(3)]
    assert sorted(load) == [4.0, 4.0, 10.0]
    assert a["t::0"] != a["t::1"]                       # the 10s test sits alone-ish
    assert set(a) == set(ids)                           # exact partition
    assert ts.choose_splitter(ids, 3, {})[0] == "hash"
    assert ts.choose_splitter(ids, 3, {"other": 1.0})[0] == "hash"
    assert ts.choose_splitter(ids, 3, durations)[0] == "duration"


def test_load_durations_reads_the_pytest_split_format(tmp_path):
    f = tmp_path / ".test_durations"
    f.write_text(json.dumps({"a::b": 1.5, "c": "x"}))
    assert ts.load_durations(f) == {"a::b": 1.5}
    assert ts.load_durations(tmp_path / "none") == {}


def test_host_shards_reads_a_plan(tmp_path):
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"shards": 4, "assign": {"Laptop": [0, 1], "tower": [2, 3]}}))
    assert ts.host_shards(plan, 4, "laptop") == [0, 1]
    assert ts.host_shards(plan, 4, "TOWER") == [2, 3]
    assert ts.host_shards(plan, 4, "vm") == []
    assert ts.host_shards("", 4) is None
    try:
        ts.host_shards(plan, 5, "laptop")
        raise AssertionError("a plan for another N must be refused")
    except ValueError:
        pass


# ---- review findings on PR #1685 (merge must not be a false green) ----

def _raw(i, n, *, ids, counts, exit_code=0, total=None, **kw):
    return sr.build_record(
        repo="R", commit="c" * 40, tree=TREE, index=i, count=n, splitter="hash",
        total=ids * n if total is None else total, ids_count=ids, counts=counts,
        exit_code=exit_code, **kw)


def test_a_shard_with_no_outcomes_for_its_tests_is_red():
    good = _raw(0, 2, ids=5, counts={"passed": 5}, total=10)
    empty = _raw(1, 2, ids=5, counts={}, total=10)
    m = sr.merge([good, empty], expect_tree=TREE, expect_count=10)
    assert m["verdict"] == "RED" and any("add up to 0" in r for r in m["reasons"])
    exit5 = _raw(1, 2, ids=5, counts={}, exit_code=5, total=10)
    assert sr.merge([good, exit5], expect_tree=TREE, expect_count=10)["verdict"] == "RED"


def test_under_reported_outcomes_are_red():
    good = _raw(0, 2, ids=5, counts={"passed": 5}, total=10)
    short = _raw(1, 2, ids=5, counts={"passed": 2}, total=10)
    m = sr.merge([good, short], expect_tree=TREE, expect_count=10)
    assert m["verdict"] == "RED" and any("add up to 2" in r for r in m["reasons"])


def test_exit_5_is_allowed_only_for_a_shard_that_selected_nothing():
    full = _raw(0, 2, ids=4, counts={"passed": 4}, total=4)
    none = _raw(1, 2, ids=0, counts={}, exit_code=5, total=4)
    m = sr.merge([full, none], expect_tree=TREE, expect_count=4)
    assert m["verdict"] == "GREEN", m["reasons"]


def test_zero_tests_is_red_even_when_shards_agree():
    rs = [_raw(i, 2, ids=0, counts={}, total=0) for i in range(2)]
    assert sr.merge(rs, expect_tree=TREE)["verdict"] == "RED"
    assert sr.merge(rs, expect_tree=TREE, expect_count=0)["verdict"] == "RED"


def test_no_expected_count_is_red_shard_agreement_is_not_proof():
    m = sr.merge(three(), expect_tree=TREE)
    assert m["verdict"] == "RED" and any("no expected test count" in r
                                         for r in m["reasons"])


def test_shard_count_must_match_the_plan():
    one = [rec(0, n=1, total=2)]
    assert sr.merge(one, expect_tree=TREE, expect_count=2)["verdict"] == "GREEN"
    m = sr.merge(one, expect_tree=TREE, expect_count=2, expect_shards=3)
    assert m["verdict"] == "RED" and any("planned 3" in r for r in m["reasons"])


def test_a_malformed_shard_field_is_red_not_a_crash():
    rs = three()
    rs[1]["shard"] = "oops"
    m = sr.merge(rs, expect_tree=TREE, expect_count=6)
    assert m["verdict"] == "RED"


def test_a_legit_run_with_skips_and_xfails_is_green():
    a = _raw(0, 2, ids=6, counts={"passed": 3, "skipped": 1, "xfailed": 1, "xpassed": 1},
             total=10, skipped_ids=["t.py::s"])
    b = _raw(1, 2, ids=4, counts={"passed": 4}, total=10)
    m = sr.merge([a, b], expect_tree=TREE, expect_count=10, expect_shards=2)
    assert m["verdict"] == "GREEN", m["reasons"]


def test_a_negative_or_non_integer_outcome_count_is_red():
    # -1 and 2.5 both sum to 5 selected tests with +1/+3 padding, so only a
    # per-count validity check can catch them.
    for bad in (-1, 2.5, "3", True, None):
        good = _raw(0, 2, ids=5, counts={"passed": 5}, total=10)
        odd = _raw(1, 2, ids=5, counts={"passed": 5}, total=10)
        odd["counts"]["skipped"] = bad
        m = sr.merge([good, odd], expect_tree=TREE, expect_count=10)
        if bad is None:                 # a null count reads as 0 elsewhere; still not an int
            assert m["verdict"] == "RED", bad
        else:
            assert m["verdict"] == "RED" and any(
                "non-negative integer" in r for r in m["reasons"]), bad
    neg = _raw(1, 2, ids=5, counts={"passed": 6}, total=10)
    neg["counts"]["failed"] = -1        # 6 - 1 == 5: adds up, but a negative is impossible
    m = sr.merge([_raw(0, 2, ids=5, counts={"passed": 5}, total=10), neg],
                 expect_tree=TREE, expect_count=10)
    assert m["verdict"] == "RED" and any("failed=-1" in r for r in m["reasons"])
