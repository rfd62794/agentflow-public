import json
import threading
from pathlib import Path

import pytest

from agentflow_budget import store


def _row(ts="2026-09-23T10:00:00-04:00"):
    return {"ts": ts, "msg_id": "m1", "session_id": "s1", "project": "p",
            "model": "claude-sonnet-4", "kind": "interactive", "units": 1.5,
            "input_tokens": 10, "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0, "output_tokens": 2}


def test_round_trip(tmp_path):
    p = tmp_path / "budget.json"
    state = {"v": store.SCHEMA, "files": {"a": {"size": 1, "offset": 1}}, "seen": ["m1"],
             "usages": [_row()]}
    store.save(p, state)
    assert store.load(p) == state


def test_save_is_atomic_via_tmp_then_replace(tmp_path):
    p = tmp_path / "budget.json"
    store.save(p, {"v": store.SCHEMA, "x": 1})
    assert not (tmp_path / "budget.json.tmp").exists()
    store.save(p, {"v": store.SCHEMA, "x": 2})
    assert store.load(p) == {"v": store.SCHEMA, "x": 2}


def test_load_missing_and_bad_json(tmp_path):
    assert store.load(tmp_path / "missing.json") == {}
    bad = tmp_path / "bad.json"
    bad.write_text("{nope", encoding="utf-8")
    assert store.load(bad) == {}
    not_a_dict = tmp_path / "list.json"
    not_a_dict.write_text("[1, 2]", encoding="utf-8")
    assert store.load(not_a_dict) == {}


def test_v1_state_drops_old_rows_for_a_rescan(tmp_path):
    p = tmp_path / "budget.json"
    v1 = {"files": {"a": {"size": 5, "offset": 5}}, "seen": ["m1"],
          "usages": [["2026-09-22T10:00:00-04:00", 3.0]],
          "limits": [["2026-09-22T12:00:00-04:00", "session", None, "t"]],
          "samples": {"2026-09-22T12:00:00-04:00": 100.0}}
    # written raw, not through save: save() stamps the schema it wrote
    p.write_text(json.dumps(v1), encoding="utf-8")
    state = store.load(p)
    assert state["v"] == store.SCHEMA
    assert "usages" not in state and "files" not in state and "seen" not in state
    # limits and calibration samples keep their shape across the migration
    assert state["limits"] == v1["limits"] and state["samples"] == v1["samples"]


def test_v2_state_is_untouched(tmp_path):
    p = tmp_path / "budget.json"
    store.save(p, {"v": 2, "usages": [_row()], "seen": ["m1"]})
    state = store.load(p)
    assert state["usages"] == [_row()] and state["seen"] == ["m1"]


def test_v2_state_drops_rows_for_a_v3_lineage_rescan(tmp_path):
    """v2 rows carry no lineage; they are dropped and rescanned so every row gets it
    (Agent_Totals_Lineage). Limits and samples keep their shape."""
    p = tmp_path / "budget.json"
    v2 = {"v": 2, "files": {"a": {"size": 5, "offset": 5}}, "seen": ["m1"],
          "usages": [_row()], "limits": [["2026-09-22T12:00:00-04:00", "session", None, "t"]]}
    p.write_text(json.dumps(v2), encoding="utf-8")         # raw: save() would stamp v4
    state = store.load(p)
    assert state["v"] == store.SCHEMA == 4
    assert "usages" not in state and "files" not in state and "seen" not in state
    assert state["limits"] == v2["limits"]


def test_save_retries_permissionerror_then_succeeds(tmp_path, monkeypatch):
    p = tmp_path / "budget.json"
    calls = []
    real_replace = store.os.replace

    def fake_replace(src, dst):
        calls.append((str(src), str(dst)))
        if len(calls) < 3:
            raise PermissionError(5, "Access is denied")
        real_replace(src, dst)

    monkeypatch.setattr(store.os, "replace", fake_replace)
    monkeypatch.setattr(store.time, "sleep", lambda _s: None)
    store.save(p, {"v": store.SCHEMA, "x": 1})
    assert store.load(p) == {"v": store.SCHEMA, "x": 1}
    assert len(calls) == 3


def test_save_raises_after_exhausted_permissionerror_retries(tmp_path, monkeypatch):
    p = tmp_path / "budget.json"
    calls = []

    def fake_replace(_src, _dst):
        calls.append(None)
        raise PermissionError(5, "Access is denied")

    monkeypatch.setattr(store.os, "replace", fake_replace)
    monkeypatch.setattr(store.time, "sleep", lambda _s: None)
    with pytest.raises(PermissionError):
        store.save(p, {"v": store.SCHEMA, "x": 1})
    assert len(calls) == store._REPLACE_RETRIES


def test_save_survives_two_concurrent_writers(tmp_path):
    """Two writers used to share one <path>.tmp name: the second os.replace found it
    already renamed away and died with FileNotFoundError. Unique tmp names per call
    make the race impossible."""
    p = tmp_path / "budget.json"
    errors = []

    def writer(x):
        try:
            store.save(p, {"v": store.SCHEMA, "x": x})
        except Exception as exc:                                     # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(x,)) for x in (1, 2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert store.load(p)["x"] in (1, 2)      # one of the two writes won; neither crashed


def test_save_tmp_name_is_unique_per_call(tmp_path, monkeypatch):
    p = tmp_path / "budget.json"
    names = []
    real_mkstemp = store.tempfile.mkstemp

    def spy(*args, **kw):
        fd, tmp = real_mkstemp(*args, **kw)
        names.append(tmp)
        return fd, tmp

    monkeypatch.setattr(store.tempfile, "mkstemp", spy)
    store.save(p, {"v": store.SCHEMA, "x": 1})
    store.save(p, {"v": store.SCHEMA, "x": 2})
    assert len(names) == 2 and names[0] != names[1]
    for name in names:
        assert Path(name).name.startswith("budget.json.")
        assert Path(name).name.endswith(".tmp")
        assert not Path(name).exists()       # every tmp was renamed away by os.replace
