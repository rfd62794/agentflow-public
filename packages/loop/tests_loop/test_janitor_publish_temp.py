"""The publish_temp janitor kind: leaked rfd-merge-* dirs under the workspace root.
Fake process tables, tmp_path only - nothing real is touched."""

import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agentflow_loop import janitor

NOW = datetime(2026, 11, 12, 12, 0, 0, tzinfo=timezone.utc)
LIVE = {"enabled": True, "dry_run": False, "kinds": {"publish_temp": True}}
BENIGN = [{"pid": 1, "ppid": 0, "name": "System", "created": 0.0, "cmdline": "idle"}]


def settings(tmp_path, cfg=None):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return SimpleNamespace(state_dir=tmp_path / "sd", workspace=ws, protected=frozenset(),
                           janitor=cfg if cfg is not None else dict(LIVE))


def seams(tmp_path, procs=BENIGN, alive=()):
    return SimpleNamespace(temp_root=lambda: tmp_path / "temp",
                           pid_alive=lambda pid: pid in alive,
                           list_processes=lambda: list(procs))


OBJ = "ab/" + "c" * 38        # a loose object under its 2-hex fan-out dir


def leak(ws, name, hours=10, files=(OBJ,)):
    d = ws / name
    d.mkdir()
    for f in files:
        (d / f).parent.mkdir(parents=True, exist_ok=True)
        (d / f).write_bytes(b"obj")
    t = (NOW - timedelta(hours=hours)).timestamp()
    for p in [*sorted(d.rglob("*"), reverse=True), d]:
        os.utime(p, (t, t))
    return d


def run(st, sm, **kw):
    return janitor.janitor_pass(st, NOW, seams=sm, kinds={"publish_temp"}, **kw)


def test_registered_and_default_on():
    assert "publish_temp" in janitor.KINDS
    assert janitor._cfg(SimpleNamespace(janitor={"enabled": True}))["kinds"]["publish_temp"]
    assert not janitor._cfg(SimpleNamespace(
        janitor={"kinds": {"publish_temp": False}}))["kinds"]["publish_temp"]


def test_aged_nonempty_dir_is_quarantined(tmp_path):
    st = settings(tmp_path)
    d = leak(st.workspace, "rfd-merge-ab12cd34")
    out = run(st, seams(tmp_path))
    assert not d.exists() and len(out["reaped"]) == 1 and not out["errors"]
    moved = list((tmp_path / "sd" / "janitor" / "trash").rglob("rfd-merge-ab12cd34-*"))
    assert len(moved) == 1 and (moved[0] / OBJ).read_bytes() == b"obj"


def test_name_match_is_case_insensitive_and_exact_prefix(tmp_path):
    st = settings(tmp_path)
    a = leak(st.workspace, "RFD-MERGE-UPPER")
    keep = [leak(st.workspace, n)
            for n in ("rfd-mergeX", "my-rfd-merge-a", "agentflow-verify-x", "repo")]
    run(st, seams(tmp_path))
    assert not a.exists() and all(k.exists() for k in keep)


def test_fresh_dir_is_not_reaped(tmp_path):
    st = settings(tmp_path)
    d = leak(st.workspace, "rfd-merge-fresh001", hours=1)
    out = run(st, seams(tmp_path))
    assert d.exists() and out["reaped"] == []
    assert any("young" in s for s in out["skipped"])


def test_recent_child_write_keeps_an_old_looking_parent(tmp_path):
    st = settings(tmp_path)
    d = leak(st.workspace, "rfd-merge-busy0001", hours=10)
    t = (NOW - timedelta(minutes=5)).timestamp()
    os.utime(d / "ab", (t, t))      # git writing into a fan-out dir bumps that dir
    run(st, seams(tmp_path))
    assert d.exists()


def test_empty_aged_dir_is_removed_directly_not_quarantined(tmp_path):
    st = settings(tmp_path)
    d = leak(st.workspace, "rfd-merge-empty001", files=())
    out = run(st, seams(tmp_path))
    assert not d.exists() and "removed (empty)" in out["reaped"][0]
    assert not (tmp_path / "sd" / "janitor" / "trash").exists()


def test_fresh_empty_dir_is_kept(tmp_path):
    st = settings(tmp_path)
    d = leak(st.workspace, "rfd-merge-empty002", hours=0.1, files=())
    run(st, seams(tmp_path))
    assert d.exists()


def test_live_pid_marker_keeps_dir_and_dead_marker_is_cleaned(tmp_path):
    st = settings(tmp_path)
    live = leak(st.workspace, "rfd-merge-live0001")
    dead = leak(st.workspace, "rfd-merge-dead0001")
    janitor._marker_for(live).write_text(json.dumps({"pid": 77}), encoding="utf-8")
    janitor._marker_for(dead).write_text(json.dumps({"pid": 78}), encoding="utf-8")
    out = run(st, seams(tmp_path, alive={77}))
    assert live.exists() and not dead.exists()
    assert not janitor._marker_for(dead).exists() and janitor._marker_for(live).exists()
    assert any("pid 77 alive" in s for s in out["skipped"])


def test_lock_file_keeps_dir(tmp_path):
    st = settings(tmp_path)
    d = leak(st.workspace, "rfd-merge-lock0001", files=(OBJ, "tmp.lock"))
    run(st, seams(tmp_path))
    assert d.exists()


def test_process_naming_the_dir_keeps_it(tmp_path):
    st = settings(tmp_path)
    d = leak(st.workspace, "rfd-merge-proc0001")
    procs = [{"pid": 9, "ppid": 1, "name": "git", "created": 0.0,
              "cmdline": f"git -C {d} x"}]
    out = run(st, seams(tmp_path, procs=procs))
    assert d.exists() and any("in use" in s for s in out["skipped"])


def test_unreadable_process_table_fails_closed(tmp_path):
    st = settings(tmp_path)
    d = leak(st.workspace, "rfd-merge-fail0001")
    out = run(st, seams(tmp_path, procs=[]))
    assert d.exists() and any("process list unavailable" in s for s in out["skipped"])


def test_process_table_is_read_once_per_pass(tmp_path):
    st = settings(tmp_path)
    for i in range(5):
        leak(st.workspace, f"rfd-merge-many000{i}")
    calls = []
    sm = seams(tmp_path)
    sm.list_processes = lambda: calls.append(1) or list(BENIGN)
    run(st, sm)
    assert len(calls) == 1


def test_dry_run_touches_nothing(tmp_path):
    st = settings(tmp_path)
    full = leak(st.workspace, "rfd-merge-dry00001")
    empty = leak(st.workspace, "rfd-merge-dry00002", files=())
    out = run(st, seams(tmp_path), dry_run=True)
    assert full.exists() and empty.exists() and len(out["reaped"]) == 2
    assert not (tmp_path / "sd").exists() and out["purged"] == []


def test_max_per_pass_cap_applies_to_both_paths(tmp_path):
    st = settings(tmp_path, {**LIVE, "caps": {"max_per_pass": 2}})
    for i in range(2):
        leak(st.workspace, f"rfd-merge-full000{i}")
        leak(st.workspace, f"rfd-merge-zero000{i}", files=())
    out = run(st, seams(tmp_path))
    assert len(out["reaped"]) == 2
    assert sum("max_per_pass reached" in s for s in out["skipped"]) == 2


def test_max_bytes_cap(tmp_path):
    st = settings(tmp_path, {**LIVE, "caps": {"max_bytes_per_pass": 5}})
    d = leak(st.workspace, "rfd-merge-bytes001", files=("ab/" + "1" * 38, "cd/" + "2" * 38))        # 6 bytes
    out = run(st, seams(tmp_path))
    assert d.exists() and any("max_bytes_per_pass" in s for s in out["skipped"])


def test_min_age_hours_is_configurable(tmp_path):
    st = settings(tmp_path, {**LIVE, "publish_temp": {"min_age_hours": 1}})
    d = leak(st.workspace, "rfd-merge-cfg00001", hours=2)
    run(st, seams(tmp_path))
    assert not d.exists()


def test_disabled_kind_reaps_nothing(tmp_path):
    st = settings(tmp_path, {"enabled": True, "dry_run": False,
                             "kinds": {"publish_temp": False}})
    d = leak(st.workspace, "rfd-merge-off00001")
    out = run(st, seams(tmp_path))
    assert d.exists() and any("publish_temp: disabled" in s for s in out["skipped"])


def test_only_direct_children_of_workspace(tmp_path):
    st = settings(tmp_path)
    (st.workspace / "Repo").mkdir()
    nested = leak(st.workspace / "Repo", "rfd-merge-nested01")
    run(st, seams(tmp_path))
    assert nested.exists()


def _link(link, target):
    """A directory link: symlink first, `mklink /J` fallback; fails the test if neither works."""
    try:
        os.symlink(target, link, target_is_directory=True)
        return
    except (OSError, NotImplementedError):
        pass
    r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                       capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if r.returncode != 0:
        pytest.fail(f"cannot create a directory link: {r.stdout}{r.stderr}")


def test_link_is_never_followed(tmp_path):
    st = settings(tmp_path)
    target = tmp_path / "precious"
    target.mkdir()
    (target / "keep.txt").write_text("k", encoding="utf-8")
    _link(st.workspace / "rfd-merge-link0001", target)
    run(st, seams(tmp_path))
    assert (target / "keep.txt").exists()


@pytest.mark.parametrize("marker", [".git", "pyproject.toml", "package.json"])
def test_project_shaped_dir_is_kept_and_reported(tmp_path, marker):
    st = settings(tmp_path)
    d = leak(st.workspace, "rfd-merge-tool", files=(marker, OBJ))
    out = run(st, seams(tmp_path))
    assert d.exists() and out["reaped"] == []
    assert any(marker in r for r in out["reported"])


def test_odd_shaped_dir_is_reported_not_reaped(tmp_path):
    st = settings(tmp_path)
    d = leak(st.workspace, "rfd-merge-odd00001", files=(OBJ, "src/main.py"))
    out = run(st, seams(tmp_path))
    assert d.exists() and out["reaped"] == []
    assert any("not scratch-shaped" in r for r in out["reported"])


def test_scratch_shape_with_pack_and_info_is_reaped(tmp_path):
    st = settings(tmp_path)
    d = leak(st.workspace, "rfd-merge-shape001",
             files=(OBJ, "pack/pack-1.pack", "pack/pack-1.idx", "info/packs"))
    out = run(st, seams(tmp_path))
    assert not d.exists() and len(out["reaped"]) == 1
