"""janitor_caches: the disk_pressure kind's uv_cache_prune and
temp_task_outputs actions - an injected runner, a tmp_path temp root and
cache dir, real quarantine moves only inside tmp_path."""

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import janitor_caches

NOW = datetime(2026, 10, 12, 15, 0, 0, tzinfo=timezone.utc)
CFG = {"volume": "C:", "ok_gb": 20.0, "aggressive_gb": 15.0,
       "critical_gb": 10.0, "temp_output_hours": 24.0}


def settings(tmp_path):
    return SimpleNamespace(state_dir=tmp_path / "sd")


def ctx(dry=False, count_cap=20, bytes_cap=2_000_000_000):
    return {"dry_run": dry, "log": False,
            "cfg": {"max_per_pass": count_cap, "max_bytes_per_pass": bytes_cap},
            "caps": {"count": 0, "bytes": 0}}


def out():
    return {"reaped": [], "reported": [], "skipped": [], "errors": []}


def aged(f: Path, hours: float) -> Path:
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("x" * 100, encoding="utf-8")
    t = (NOW - timedelta(hours=hours)).timestamp()
    os.utime(f, (t, t))
    return f


# --- temp_task_outputs ---------------------------------------------------------


def test_old_task_outputs_quarantine_young_ones_stay(tmp_path):
    st = settings(tmp_path)
    seams = SimpleNamespace(temp_root=lambda: tmp_path)
    oldf = aged(tmp_path / "claude" / "sess-1" / "tasks" / "t1.output", 30)
    young = aged(tmp_path / "claude" / "sess-1" / "tasks" / "t2.output", 1)
    o = out()
    freed = janitor_caches.temp_task_outputs(st, NOW, seams, o, ctx(), CFG)
    assert freed == 100 and not oldf.exists() and young.exists()
    trash = list((tmp_path / "sd" / "janitor" / "trash" / "2026-10-12").iterdir())
    assert len(trash) == 1 and trash[0].name.startswith("t1.output-")
    assert len(o["reaped"]) == 1 and "task output, age 30.0h" in o["reaped"][0]


def test_a_scratchpad_dir_is_never_reached(tmp_path):
    """The glob is claude/*/tasks/*.output - a session's scratchpad lives at
    claude/*/scratchpad/, a shape the glob cannot spell. An ancient file in
    one stays put."""
    st = settings(tmp_path)
    seams = SimpleNamespace(temp_root=lambda: tmp_path)
    scratch = aged(tmp_path / "claude" / "sess-2" / "scratchpad" / "note.output", 90)
    o = out()
    freed = janitor_caches.temp_task_outputs(st, NOW, seams, o, ctx(), CFG)
    assert freed == 0 and scratch.exists() and o["reaped"] == []


def test_dry_run_reports_would_free_and_the_tree_is_byte_identical(tmp_path):
    st = settings(tmp_path)
    seams = SimpleNamespace(temp_root=lambda: tmp_path)
    f = aged(tmp_path / "claude" / "s" / "tasks" / "a.output", 48)
    snapshot = {p.relative_to(tmp_path): p.read_bytes()
                for p in tmp_path.rglob("*") if p.is_file()}
    o = out()
    freed = janitor_caches.temp_task_outputs(st, NOW, seams, o, ctx(dry=True), CFG)
    assert freed == 100 and f.exists()
    assert len(o["reaped"]) == 1                  # the simulated move is reported
    assert {p.relative_to(tmp_path): p.read_bytes()
            for p in tmp_path.rglob("*") if p.is_file()} == snapshot
    assert not (tmp_path / "sd" / "janitor").exists()


def test_the_count_cap_bounds_one_sweep(tmp_path):
    st = settings(tmp_path)
    seams = SimpleNamespace(temp_root=lambda: tmp_path)
    for i in range(2):
        aged(tmp_path / "claude" / "s" / "tasks" / f"f{i}.output", 48)
    o = out()
    freed = janitor_caches.temp_task_outputs(st, NOW, seams, o,
                                             ctx(count_cap=1), CFG)
    assert freed == 100 and len(o["reaped"]) == 1
    assert any("max_per_pass" in s for s in o["skipped"])


def test_the_bytes_cap_bounds_one_sweep(tmp_path):
    st = settings(tmp_path)
    seams = SimpleNamespace(temp_root=lambda: tmp_path)
    for i in range(2):
        aged(tmp_path / "claude" / "s" / "tasks" / f"f{i}.output", 48)
    o = out()
    freed = janitor_caches.temp_task_outputs(st, NOW, seams, o,
                                             ctx(bytes_cap=150), CFG)
    assert freed == 100 and len(o["reaped"]) == 1
    assert any("max_bytes_per_pass" in s for s in o["skipped"])


def test_a_file_younger_than_temp_output_hours_is_kept(tmp_path):
    st = settings(tmp_path)
    seams = SimpleNamespace(temp_root=lambda: tmp_path)
    f = aged(tmp_path / "claude" / "s" / "tasks" / "live.output", 23)
    o = out()
    freed = janitor_caches.temp_task_outputs(st, NOW, seams, o, ctx(), CFG)
    assert freed == 0 and f.exists()


# --- uv_cache_prune ------------------------------------------------------------


def test_prune_runs_the_injected_runner_and_reports_the_delta(tmp_path):
    st = settings(tmp_path)
    cache = tmp_path / "uvcache"
    (cache / "a").mkdir(parents=True)
    (cache / "a" / "blob").write_bytes(b"x" * 50)
    calls = []

    def run(argv, timeout=None):
        calls.append(list(argv))
        (cache / "a" / "blob").write_bytes(b"x" * 10)   # the prune shrank it
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    seams = SimpleNamespace(run=run, uv_cache_dir=lambda: cache)
    o = out()
    freed = janitor_caches.uv_cache_prune(st, NOW, seams, o, ctx(), CFG)
    assert calls == [["uv", "cache", "prune"]]
    assert freed == 40 and o["errors"] == []


def test_dry_run_never_invokes_the_runner(tmp_path):
    st = settings(tmp_path)
    calls = []
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "blob").write_bytes(b"x" * 30)
    seams = SimpleNamespace(run=lambda *a, **k: calls.append(a),
                            uv_cache_dir=lambda: cache)
    o = out()
    freed = janitor_caches.uv_cache_prune(st, NOW, seams, o, ctx(dry=True), CFG)
    assert calls == [] and freed == 30           # the measured estimate
    assert (cache / "blob").exists()


def test_no_run_seam_is_an_error_never_a_real_subprocess(tmp_path):
    st = settings(tmp_path)
    o = out()
    freed = janitor_caches.uv_cache_prune(st, NOW, SimpleNamespace(), o,
                                          ctx(), CFG)
    assert freed == 0
    assert o["errors"] == ["disk_pressure: uv_cache_prune: no run seam"]


def test_a_nonzero_exit_reports_the_code(tmp_path):
    st = settings(tmp_path)
    seams = SimpleNamespace(
        run=lambda argv, timeout=None: SimpleNamespace(returncode=1),
        uv_cache_dir=lambda: tmp_path / "nope")
    o = out()
    janitor_caches.uv_cache_prune(st, NOW, seams, o, ctx(), CFG)
    assert o["errors"] == ["disk_pressure: uv_cache_prune: exit 1"]


def test_a_raising_runner_is_an_errors_line(tmp_path):
    st = settings(tmp_path)
    def boom(argv, timeout=None):
        raise OSError("spawn denied")
    seams = SimpleNamespace(run=boom, uv_cache_dir=lambda: tmp_path / "c")
    o = out()
    freed = janitor_caches.uv_cache_prune(st, NOW, seams, o, ctx(), CFG)
    assert freed == 0 and any("spawn denied" in e for e in o["errors"])
