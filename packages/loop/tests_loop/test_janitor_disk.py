"""The `disk_pressure` kind: free-space tiers driving the janitor's own
kinds - fake free GB, spies on the borrowed kinds, a tmp_path temp root and
worktrees root. Never a real volume, process, repo or `uv` invocation.
"""

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import janitor, janitor_disk, janitor_done_worktrees

NOW = datetime(2026, 10, 12, 15, 0, 0, tzinfo=timezone.utc)
DISK = {"ok_gb": 20, "aggressive_gb": 15, "critical_gb": 10}


def settings(tmp_path, janitor_cfg=None, **disk):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    cfg = {"enabled": True, "dry_run": False,
           "kinds": {"disk_pressure": True}}
    if disk:
        cfg["disk"] = disk
    if janitor_cfg:
        cfg.update(janitor_cfg)
    return SimpleNamespace(state_dir=tmp_path / "sd", workspace=ws,
                           protected=frozenset(), janitor=cfg)


def seams(tmp_path, *, free=50.0, run=None):
    (tmp_path / "temp").mkdir(exist_ok=True)
    return SimpleNamespace(
        temp_root=lambda: tmp_path / "temp",
        pid_alive=lambda pid: False,
        list_processes=lambda: [{"pid": 1, "ppid": 0, "name": "sys",
                                 "created": 0.0, "cmdline": "kernel"}],
        git=lambda repo, *a: (1, ""),
        repos=lambda: [],
        worktrees_root=lambda: tmp_path / "wt",
        is_protected=lambda r: False,
        disk_free_gb=lambda _v: free,
        run=run or (lambda argv, timeout=None: SimpleNamespace(returncode=0)),
        uv_cache_dir=lambda: tmp_path / "uvcache",
    )


def actions_of(out):
    return [r.split("action=", 1)[1].split(" ", 1)[0]
            for r in out["reported"] if "action=" in r]


def state_of(tmp_path):
    p = tmp_path / "sd" / "janitor" / "disk_pressure.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else None


# --- registration and gating -----------------------------------------------------


def test_the_kind_is_registered(tmp_path):
    assert "disk_pressure" in janitor.KINDS
    assert "disk_pressure" not in janitor.NOT_YET_BUILT


def test_a_disabled_kind_lands_in_skipped(tmp_path):
    st = settings(tmp_path, janitor_cfg={"kinds": {}}, **DISK)
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path))
    assert ("disk_pressure: disabled ([janitor.kinds] disk_pressure = false)"
            in out["skipped"])


# --- the reading ------------------------------------------------------------------


def test_ok_tier_runs_no_actions_and_writes_the_state_file(tmp_path):
    st = settings(tmp_path, **DISK)
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path, free=50.0))
    assert out["reaped"] == [] and out["errors"] == []
    assert actions_of(out) == []
    state = state_of(tmp_path)
    assert state["tier"] == "ok" and state["free_gb"] == 50.0
    assert state["volume"] == "C:"


def test_unreadable_free_space_is_ok_plus_one_errors_line(tmp_path):
    st = settings(tmp_path, **DISK)
    sm = seams(tmp_path)
    sm.disk_free_gb = lambda _v: (_ for _ in ()).throw(OSError("wmi gone"))
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert [e for e in out["errors"] if "disk_pressure" in e] == [
        "disk_pressure: free space on C: unreadable - tier 'ok'"]
    assert out["reaped"] == []
    state = state_of(tmp_path)
    assert state["tier"] == "ok" and state["free_gb"] is None


def test_no_disk_seam_is_a_no_op_never_a_probe(tmp_path):
    """A seams namespace that does not scope a volume read leaves the kind
    inert: nothing in out, no state file, and above all no real-machine
    probe (the all-kinds-enabled pass in test_janitor_worktrees depends on
    this - its counts cannot carry a new line)."""
    st = settings(tmp_path, **DISK)
    sm = seams(tmp_path)
    del sm.disk_free_gb
    out = janitor.janitor_pass(st, NOW, seams=sm)
    for bucket in ("reaped", "reported", "skipped", "errors"):
        assert not any("disk_pressure" in s for s in out[bucket])
    assert state_of(tmp_path) is None


# --- the action lists --------------------------------------------------------------


def test_housekeeping_runs_its_list_and_no_more(tmp_path, monkeypatch):
    st = settings(tmp_path, **DISK)
    sm = seams(tmp_path, free=18.0)
    called = []
    monkeypatch.setattr(janitor, "_verify_dirs",
                        lambda *a, **k: called.append("verify_dirs"))
    real_dw = janitor_done_worktrees.done_worktrees

    def dw_spy(s, now, seams_, out, ctx):
        called.append(("done_worktrees", getattr(s, "janitor", {})
                       .get("done_worktrees", {}).get("min_age_minutes")))
        return real_dw(s, now, seams_, out, ctx)

    monkeypatch.setattr(janitor_done_worktrees, "done_worktrees", dw_spy)
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert actions_of(out) == ["uv_cache_prune", "temp_task_outputs",
                               "done_worktrees"]
    assert "verify_dirs" not in called
    assert called == [("done_worktrees", None)]        # its own proofs, default age


def test_aggressive_lowers_both_age_floors(tmp_path, monkeypatch):
    st = settings(tmp_path, **DISK)
    sm = seams(tmp_path, free=12.0)
    seen = {}
    real_vd = janitor._verify_dirs

    def vd_spy(s, now, seams_, out, ctx):
        seen["verify_min_age_hours"] = ctx.get("verify_min_age_hours")
        return real_vd(s, now, seams_, out, ctx)

    def dw_spy(s, now, seams_, out, ctx):
        seen["dw_min_age"] = s.janitor["done_worktrees"]["min_age_minutes"]
        seen["dw_copy_keeps_the_rest"] = (
            isinstance(s, SimpleNamespace) and s.state_dir == tmp_path / "sd")

    monkeypatch.setattr(janitor, "_verify_dirs", vd_spy)
    monkeypatch.setattr(janitor_done_worktrees, "done_worktrees", dw_spy)
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert seen["verify_min_age_hours"] == 1
    assert seen["dw_min_age"] == 10
    assert seen["dw_copy_keeps_the_rest"] is True
    assert actions_of(out) == ["uv_cache_prune", "temp_task_outputs",
                               "done_worktrees", "verify_dirs"]


def test_critical_runs_the_aggressive_list_and_reports_critical(tmp_path):
    st = settings(tmp_path, **DISK)
    sm = seams(tmp_path, free=5.0)
    out = janitor.janitor_pass(st, NOW, seams=sm)
    crit = [r for r in out["reported"]
            if r.startswith("disk_pressure: tier=critical")]
    assert any("nothing more is deleted" in r for r in crit)
    assert actions_of(out) == ["uv_cache_prune", "temp_task_outputs",
                               "done_worktrees", "verify_dirs"]


def test_the_aggressive_verify_floor_really_drops_to_one_hour(tmp_path):
    """A markerless verify dir aged 3h is under the 6h default - it is reaped
    only because the aggressive tier lowered the floor to 1h."""
    st = settings(tmp_path, **DISK)
    sm = seams(tmp_path, free=12.0)
    d = tmp_path / "temp" / "agentflow-verify-ag3"
    d.mkdir()
    t = (NOW - timedelta(hours=3)).timestamp()
    os.utime(d, (t, t))
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert not d.exists()
    assert any("agentflow-verify-ag3" in r for r in out["reaped"])


def test_housekeeping_keeps_the_6h_verify_floor(tmp_path):
    """The same 3h-old markerless dir at housekeeping: verify_dirs is not in
    that tier's list at all, so the dir stands."""
    st = settings(tmp_path, **DISK)
    sm = seams(tmp_path, free=18.0)
    d = tmp_path / "temp" / "agentflow-verify-hk3"
    d.mkdir()
    t = (NOW - timedelta(hours=3)).timestamp()
    os.utime(d, (t, t))
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert d.exists()
    assert "verify_dirs" not in actions_of(out)


# --- dry run and reporting ----------------------------------------------------------


def test_dry_run_reports_would_free_and_touches_nothing(tmp_path):
    st = settings(tmp_path, janitor_cfg={"dry_run": True}, **DISK)
    calls = []
    sm = seams(tmp_path, free=5.0,
               run=lambda *a, **k: calls.append(a))
    aged = tmp_path / "temp" / "claude" / "s" / "tasks" / "a.output"
    aged.parent.mkdir(parents=True)
    aged.write_text("x" * 60, encoding="utf-8")
    t = (NOW - timedelta(hours=48)).timestamp()
    os.utime(aged, (t, t))
    snapshot = {p.relative_to(tmp_path / "temp"): p.read_bytes()
                for p in (tmp_path / "temp").rglob("*") if p.is_file()}
    out = janitor.janitor_pass(st, NOW, seams=sm)
    assert calls == []                              # uv cache prune never ran
    assert aged.exists()
    assert {p.relative_to(tmp_path / "temp"): p.read_bytes()
            for p in (tmp_path / "temp").rglob("*") if p.is_file()} == snapshot
    assert not (tmp_path / "sd" / "janitor" / "trash").exists()
    lines = [r for r in out["reported"] if "action=" in r]
    assert all("tier=critical" in r and "free=5.0GB" in r and "would_free=" in r
               for r in lines)
    assert actions_of(out) == ["uv_cache_prune", "temp_task_outputs",
                               "done_worktrees", "verify_dirs"]


def test_a_dry_run_preview_writes_no_state_file(tmp_path):
    st = settings(tmp_path, **DISK)
    sm = seams(tmp_path, free=12.0)
    janitor.janitor_pass(st, NOW, dry_run=True, seams=sm)
    assert state_of(tmp_path) is None


def test_the_report_line_names_tier_free_action_and_bytes(tmp_path):
    st = settings(tmp_path, **DISK)
    sm = seams(tmp_path, free=18.0)
    out = janitor.janitor_pass(st, NOW, seams=sm)
    line = next(r for r in out["reported"] if "action=temp_task_outputs" in r)
    assert "disk_pressure: tier=housekeeping free=18.0GB" in line
    assert "would_free=" in line


def test_uv_cache_prune_is_never_called_at_ok(tmp_path):
    st = settings(tmp_path, **DISK)
    calls = []
    sm = seams(tmp_path, free=50.0, run=lambda *a, **k: calls.append(a))
    janitor.janitor_pass(st, NOW, seams=sm)
    assert calls == []
