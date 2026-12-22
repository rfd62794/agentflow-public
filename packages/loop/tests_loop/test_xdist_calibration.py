"""xdist_calibration: the pure half - the record file under state, the -rA
outcome parse, the identical-and-faster decision, collect/sample parsing,
the 20% staleness check, and the pending/request/note_run_total helpers."""

import json

from agentflow_loop import xdist_calibration as xc


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_record_round_trip_and_corrupt_load(tmp_path):
    state = tmp_path / "state"
    assert xc.load(state, "r") is None                    # no file
    xc.save(state, "r", {"enabled": True, "n": 4})
    assert xc.path_for(state, "r") == \
        state / "verify" / "r" / "xdist-calibration.json"
    assert xc.load(state, "r") == {"enabled": True, "n": 4}
    xc.path_for(state, "r").write_text("{not json", encoding="utf-8")
    assert xc.load(state, "r") is None                    # corrupt
    xc.path_for(state, "r").write_text("[1, 2]", encoding="utf-8")
    assert xc.load(state, "r") is None                    # not a dict


def test_outcomes_parse_rA_lines():
    out = "\n".join([
        "PASSED tests/test_a.py::test_one",
        "FAILED tests/test_a.py::test_two - assert 1 == 2",
        "SKIPPED [1] tests/test_b.py:12: needs xdist",
        "ERROR tests/test_c.py::test_three - fixture blew up",
        "3 passed, 1 failed, 1 skipped in 12.3s"])
    assert xc.outcomes_of(out) == {
        "tests/test_a.py::test_one": "PASSED",
        "tests/test_a.py::test_two": "FAILED",
        "tests/test_b.py:12": "SKIPPED",
        "tests/test_c.py::test_three": "ERROR"}


def test_outcomes_worst_wins_a_duplicate():
    out = ("PASSED tests/t.py::t1\n"
           "FAILED tests/t.py::t1 - retry outcome\n")
    assert xc.outcomes_of(out) == {"tests/t.py::t1": "FAILED"}
    assert xc.outcomes_of("") == {}
    assert xc.outcomes_of(None) == {}


def test_compare_identical_diff_and_empty():
    a = {"t.py::a": "PASSED", "t.py::b": "SKIPPED"}
    assert xc.compare(a, dict(a)) == []
    diff = xc.compare(a, {"t.py::a": "PASSED", "t.py::b": "FAILED",
                          "t.py::c": "PASSED"})
    assert diff == ["t.py::b", "t.py::c"]
    assert xc.compare({}, a) == ["<no per-test output>"]
    assert xc.compare(a, {}) == ["<no per-test output>"]


def test_decide_gates():
    on, why = xc.decide(60.0, 40.0, [], min_speedup=1.25, min_serial_s=20.0)
    assert on and "identical" in why
    on, why = xc.decide(60.0, 40.0, ["t.py::x"], min_speedup=1.25,
                        min_serial_s=20.0)
    assert not on and "differ" in why
    on, why = xc.decide(10.0, 5.0, [], min_speedup=1.25, min_serial_s=20.0)
    assert not on and "too fast" in why
    on, why = xc.decide(60.0, 50.0, [], min_speedup=1.25, min_serial_s=20.0)
    assert not on and "not faster" in why


def test_collect_of_parses_ids_and_last_total():
    out = "\n".join(["tests/test_a.py::test_one",
                     "tests/test_a.py::test_two",
                     "tests/test_b.py::test_three",
                     "3 tests collected in 0.01s"])
    total, ids = xc.collect_of(out)
    assert total == 3 and len(ids) == 3
    total, ids = xc.collect_of("12 collected\n")
    assert total == 12 and ids == []


def test_sample_files_whole_files_until_cap():
    ids = [f"b/test_b.py::t{i}" for i in range(250)]
    ids += [f"a/test_a.py::t{i}" for i in range(100)]
    ids += ["c/test_c.py::t0"]
    files = xc.sample_files(ids, 300)
    # sorted order: a(100) < 300, +b(250) = 350 >= 300 - c is never reached
    assert files == ["a/test_a.py", "b/test_b.py"]
    many = [f"f{i:03d}.py::t0" for i in range(250)]
    assert len(xc.sample_files(many, 300)) == xc.MAX_SAMPLE_FILES


def test_stale_thresholds():
    rec = {"tests": 100, "enabled": True}
    assert xc.stale(None, 100)
    assert xc.stale({"pending": True}, 100)
    assert not xc.stale(rec, 100)
    assert not xc.stale(rec, 120)                        # exactly 20%: fine
    assert xc.stale(rec, 121)                            # over 20%
    assert xc.stale(rec, 79)
    assert not xc.stale(rec, None)                       # unknown: no proof


def test_request_calibration_only_when_no_record(tmp_path):
    state = tmp_path / "state"
    xc.request_calibration(state, "r")
    assert xc.load(state, "r") == {"pending": True}
    assert xc.pending(state, "r")
    xc.save(state, "r", {"enabled": True, "tests": 10, "pending": False})
    xc.request_calibration(state, "r")                   # decided: untouched
    assert xc.load(state, "r")["enabled"] is True
    assert not xc.pending(state, "r")


def test_note_run_total(tmp_path):
    state = tmp_path / "state"
    xc.note_run_total(state, "r", 0)                     # says nothing
    assert xc.load(state, "r") is None
    xc.note_run_total(state, "r", 200)                   # first run: pending
    assert xc.load(state, "r") == {"pending": True}
    xc.save(state, "r", {"enabled": True, "tests": 200, "pending": False})
    xc.note_run_total(state, "r", 210)                   # small move: stands
    assert xc.load(state, "r")["pending"] is False
    xc.note_run_total(state, "r", 300)                   # >20%: re-pended
    rec = xc.load(state, "r")
    assert rec["pending"] is True and rec["enabled"] is True
