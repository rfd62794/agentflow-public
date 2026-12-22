"""Bounded + cached scratch-dir sizing (doctor's workspace-scratch-dirs line)."""
import json
import time
from pathlib import Path
from types import SimpleNamespace

from directive_queue_mcp import scratch_size
from directive_queue_mcp.scanner import scratch_line


def _tree(root: Path, files: int, size: int = 10) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for i in range(files):
        sub = root / f"d{i % 5}"
        sub.mkdir(exist_ok=True)
        (sub / f"f{i}.bin").write_bytes(b"x" * size)
    return root


def test_small_tree_is_exact_and_untruncated(tmp_path):
    root = _tree(tmp_path / "t", 12)
    assert scratch_size.bounded_walk(root) == (120, False)


def test_file_budget_truncates_a_big_tree_quickly(tmp_path):
    root = _tree(tmp_path / "t", 400)
    t0 = time.monotonic()
    size, truncated = scratch_size.bounded_walk(root, max_files=50)
    assert truncated is True
    assert 0 < size < 4000          # a floor, not the full 4000
    assert time.monotonic() - t0 < 2


def test_time_budget_truncates(tmp_path):
    root = _tree(tmp_path / "t", 20)
    ticks = iter(range(0, 1000))
    size, truncated = scratch_size.bounded_walk(root, max_seconds=3, clock=lambda: next(ticks))
    assert truncated is True and size < 200


def test_walk_never_follows_links(tmp_path):
    root = _tree(tmp_path / "t", 3)
    outside = _tree(tmp_path / "outside", 50)
    try:
        (root / "link").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        return                       # no symlink privilege on this box
    assert scratch_size.bounded_walk(root) == (30, False)


def test_scratch_line_marks_a_truncated_total(tmp_path, monkeypatch):
    _tree(tmp_path / "_wt", 10)
    monkeypatch.setattr(scratch_size, "bounded_walk",
                        lambda p, **kw: (5 * 1_048_576, True))
    line = scratch_line(tmp_path)
    assert ">= 5.0 MiB (walk truncated)" in line
    assert line.startswith("workspace-scratch-dirs: 1 dirs")


def test_scratch_line_exact_has_no_marker(tmp_path):
    _tree(tmp_path / "_wt", 3)
    line = scratch_line(tmp_path)
    assert "truncated" not in line and ">=" not in line


def _counting_walk(calls, result=(100, False)):
    def walk(p, **kw):
        calls.append(Path(p).name)
        return result
    return walk


def test_cache_hit_avoids_the_walk(tmp_path):
    d = _tree(tmp_path / "_wt", 2)
    state = tmp_path / "state"
    calls: list[str] = []
    walk = _counting_walk(calls)
    assert scratch_size.measure([d], state_dir=state, walk=walk) == (100, False)
    assert scratch_size.measure([d], state_dir=state, walk=walk) == (100, False)
    assert calls == ["_wt"]          # second call served from the cache


def test_cache_keeps_the_truncated_flag(tmp_path):
    d = _tree(tmp_path / "_wt", 2)
    state = tmp_path / "state"
    walk = _counting_walk([], result=(7, True))
    scratch_size.measure([d], state_dir=state, walk=walk)
    assert scratch_size.measure([d], state_dir=state, walk=_counting_walk([])) == (7, True)


def test_cache_expires_after_the_ttl(tmp_path):
    d = _tree(tmp_path / "_wt", 2)
    state = tmp_path / "state"
    calls: list[str] = []
    walk = _counting_walk(calls)
    scratch_size.measure([d], state_dir=state, walk=walk, now=lambda: 1000.0)
    scratch_size.measure([d], state_dir=state, walk=walk, now=lambda: 1000.0 + 60)
    assert len(calls) == 1
    scratch_size.measure([d], state_dir=state, walk=walk,
                         now=lambda: 1000.0 + scratch_size.CACHE_TTL_S + 1)
    assert len(calls) == 2


def test_cache_invalidates_when_the_dir_mtime_changes(tmp_path):
    d = _tree(tmp_path / "_wt", 2)
    state = tmp_path / "state"
    calls: list[str] = []
    walk = _counting_walk(calls)
    scratch_size.measure([d], state_dir=state, walk=walk)
    (d / "new.bin").write_bytes(b"y")
    import os
    os.utime(d, (time.time() + 50, time.time() + 50))
    scratch_size.measure([d], state_dir=state, walk=walk)
    assert len(calls) == 2


def test_corrupt_or_malformed_cache_is_tolerated(tmp_path):
    d = _tree(tmp_path / "_wt", 2)
    state = tmp_path / "state"
    state.mkdir()
    cache = state / scratch_size.CACHE_FILE
    for junk in ("{not json", "[1, 2]", json.dumps({str(d): "oops"}),
                 json.dumps({str(d): {"mtime": d.stat().st_mtime, "ts": "x"}})):
        cache.write_text(junk, encoding="utf-8")
        calls: list[str] = []
        assert scratch_size.measure([d], state_dir=state, walk=_counting_walk(calls)) == (100, False)
        assert calls == ["_wt"]      # walked, did not raise


def test_unwritable_state_dir_never_raises(tmp_path):
    d = _tree(tmp_path / "_wt", 2)
    blocker = tmp_path / "blocker"
    blocker.write_text("a file, not a dir", encoding="utf-8")
    assert scratch_size.measure([d], state_dir=blocker / "sub",
                                walk=_counting_walk([])) == (100, False)


def test_total_budget_skips_remaining_dirs_and_flags_truncated(tmp_path):
    dirs = [_tree(tmp_path / f"_wt{i}", 1) for i in range(3)]
    ticks = iter([0.0, 0.0, 0.0, 99.0, 99.0, 99.0, 99.0, 99.0])
    calls: list[str] = []
    total, truncated = scratch_size.measure(dirs, state_dir=tmp_path / "s", total_seconds=10,
                                            walk=_counting_walk(calls), clock=lambda: next(ticks))
    assert truncated is True and total == 100 and len(calls) == 1


def test_doctor_passes_state_dir_to_scratch_line(tmp_path):
    from agentflow_loop import doctor
    ws, state = tmp_path / "ws", tmp_path / "state"
    _tree(ws / "_wt", 3)
    settings = SimpleNamespace(workspace=str(ws), state_dir=str(state))
    ok, line = doctor.workspace_scratch_checks(settings)[0]
    assert ok is False and "workspace-scratch-dirs: 1 dirs" in line
    assert (state / scratch_size.CACHE_FILE).is_file()
