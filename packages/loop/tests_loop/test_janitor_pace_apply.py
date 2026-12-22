"""Applying a Pace to janitor_pass: ordering, deferral, config invariants,
fail-open wiring and the pass/report record."""

import copy
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import janitor, janitor_pace_io
from agentflow_loop.janitor import KINDS
from agentflow_loop.janitor_pace import Pace
from agentflow_loop.janitor_pace_apply import apply, line
from agentflow_loop.janitor_worktrees_summary import report_text

NOW = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)


def pace(level, budget, *, heavy=True, reasons=("cpu 80%",), scale=None, max_per_pass=20):
    return Pace(level, budget,
                scale or {"cheap": 1.0, "walk": 1.0, "heavy": 1.0},
                max_per_pass, heavy, list(reasons), "measured", 20, 300, 90)


def cfg(**over):
    kinds = {"ledgers": True, "verify_dirs": True, "disk_pressure": True,
             "done_worktrees": True, "session_worktrees": False,
             "future_kind": True}
    out = {"enabled": True, "dry_run": False, "pass_budget_s": 90,
           "max_per_pass": 20, "purge_max_folders": 3,
           "kind_budget_s": {"ledgers": 60, "verify_dirs": 60, "disk_pressure": 60,
                             "done_worktrees": 240, "session_worktrees": 240,
                             "future_kind": 30},
           "kinds": kinds, "proof": {"must": "stay"}, "protected": ("repo",),
           "retention_days": 7, "apply": {"enabled": False}}
    out.update(over)
    return out


def ordered(*names):
    return list(names)


def test_busy_defers_walk_and_heavy_but_never_a_disabled_kind():
    before = copy.deepcopy(cfg())
    busy = pace("busy", 45, heavy=False,
                scale={"cheap": 0.5, "walk": 0.0, "heavy": 0.0})
    cfg2, order, deferred = apply(before, busy,
                                  ordered("ledgers", "verify_dirs", "disk_pressure",
                                          "done_worktrees", "session_worktrees", "future_kind"))
    assert order == ["ledgers", "verify_dirs", "disk_pressure",
                     "done_worktrees", "session_worktrees", "future_kind"]
    names = [d.split(":", 1)[0] for d in deferred]
    assert names == ["verify_dirs", "disk_pressure", "done_worktrees", "future_kind"]
    assert "session_worktrees" not in names                  # disabled kinds stay out
    assert all(": paced (busy: cpu 80%)" in d for d in deferred)
    assert cfg2["pass_budget_s"] == 45 and cfg2["max_per_pass"] == 20
    assert cfg2["kind_budget_s"]["ledgers"] == 30
    assert cfg2["kind_budget_s"]["disk_pressure"] == 20      # scaled 0, floored
    assert cfg2["kind_budget_s"]["done_worktrees"] == 20
    assert cfg2["purge_max_folders"] == 1
    assert before["kind_budget_s"]["done_worktrees"] == 240  # input never mutated


def test_apply_changes_only_time_count_order_and_the_trash_cap():
    before = cfg()
    cfg2, _order, _deferred = apply(before, pace("busy", 45, heavy=False),
                                    ordered("ledgers", "done_worktrees"))
    changed = {k for k in before if before[k] != cfg2[k]}
    assert changed <= {"pass_budget_s", "max_per_pass", "kind_budget_s", "purge_max_folders"}
    for key in ("enabled", "dry_run", "kinds", "proof", "protected", "retention_days", "apply"):
        assert cfg2[key] == before[key]


def test_pressure_moves_disk_pressure_and_done_worktrees_first():
    rows = ordered("ledgers", "verify_dirs", "done_worktrees", "disk_pressure",
                   "session_worktrees")
    _cfg2, order, deferred = apply(cfg(), pace("pressure", 180), rows)
    assert order[:2] == ["disk_pressure", "done_worktrees"]
    assert order[2:] == ["ledgers", "verify_dirs", "session_worktrees"]
    assert deferred == []


def test_pressure_with_low_ram_still_defers_heavy():
    low_ram = pace("pressure", 180, heavy=False, reasons=("ram 2GB < 4GB floor",),
                   scale={"cheap": 1.0, "walk": 2.0, "heavy": 2.0})
    _cfg2, order, deferred = apply(cfg(), low_ram,
                                   ordered("ledgers", "verify_dirs", "done_worktrees",
                                           "session_worktrees"))
    assert order == ["done_worktrees", "ledgers", "verify_dirs", "session_worktrees"]
    names = [d.split(":", 1)[0] for d in deferred]
    assert names == ["done_worktrees"]
    assert "ram 2GB < 4GB floor" in deferred[0]
    assert "session_worktrees" not in names


def test_normal_and_quiet_keep_the_given_order_and_defer_nothing():
    rows = ordered("ledgers", "verify_dirs", "done_worktrees")
    for level in ("normal", "quiet"):
        _cfg2, order, deferred = apply(cfg(), pace(level, 90), rows)
        assert order == rows and deferred == []


def test_unlisted_kinds_are_heavy_fail_safe_in_apply():
    busy = pace("busy", 45, heavy=False)
    _cfg2, _order, deferred = apply(cfg(), busy, ordered("future_kind"))
    assert deferred == ["future_kind: paced (busy: cpu 80%)"]


def test_pace_line_matches_the_busy_report_shape():
    busy = pace("busy", 45, heavy=False, reasons=("cpu 78%", "work window", "ide session"))
    got = line(busy, 90, ["done_worktrees: paced (busy: cpu 78%)"])
    assert got == "pace: busy (cpu 78%, work window, ide session) budget 45s of 90s, heavy deferred"


# --- janitor_pass wiring ---------------------------------------------------------


def all_kind_toggles(**on):
    out = {k: False for k in KINDS}
    out.update(on)
    return out


def settings(tmp_path, pace_cfg=True, kinds=None):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return SimpleNamespace(state_dir=tmp_path / "sd", workspace=ws, protected=frozenset(),
                           janitor={"enabled": True, "dry_run": True,
                                    "kinds": kinds or all_kind_toggles(ledgers=True),
                                    "pace": {"enabled": pace_cfg}})


def pass_rows(st):
    path = Path(st.state_dir) / "janitor.jsonl"
    return ([json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            if path.is_file() else [])


def busy_inputs():
    return {"volumes": [{"drive": "C:", "free_gb": 100.0, "tier": "ok"}],
            "ram_free_gb": 16.0, "cpu_pct": 80.0, "power_mode": "normal",
            "on_battery": False, "foreground": [], "now": NOW}


def test_wired_busy_pass_defers_heavy_records_out_and_reports(monkeypatch, tmp_path):
    kinds = all_kind_toggles(ledgers=True, done_worktrees=True)
    st = settings(tmp_path, kinds=kinds)
    monkeypatch.setattr(janitor_pace_io, "read_inputs", lambda settings, now, seams: busy_inputs())
    ran = []
    monkeypatch.setattr("agentflow_loop.janitor_done_worktrees.done_worktrees",
                        lambda settings, now, seams, out, ctx: ran.append("done_worktrees"))
    out = janitor.janitor_pass(st, NOW, seams=SimpleNamespace())
    assert ran == []                                  # paced away: the kind never ran
    assert out["pace"] == "pace: busy (cpu 80%) budget 45s of 90s, heavy deferred"
    assert out["deferred"] == ["done_worktrees: paced (busy: cpu 80%)"]
    assert "done_worktrees" not in out.get("over_budget", [])
    rows = pass_rows(st)
    assert rows[-1]["pace"]["level"] == "busy"
    assert rows[-1]["pace"]["budget_s"] == 45
    assert rows[-1]["pace"]["reasons"] == ["cpu 80%"]
    assert rows[-1]["pace"]["volumes"] == busy_inputs()["volumes"]
    assert rows[-1]["pace"]["confidence"] == "measured"
    assert rows[-1]["pace_line"] == out["pace"]
    report = report_text(st.state_dir, janitor._cfg(st))
    assert "pace: busy (cpu 80%) budget 45s of 90s, heavy deferred" in report
    assert "deferred: done_worktrees: paced (busy: cpu 80%)" in report


def test_pressure_order_runs_disk_pressure_before_done_worktrees(monkeypatch, tmp_path):
    kinds = all_kind_toggles(disk_pressure=True, done_worktrees=True)
    st = settings(tmp_path, kinds=kinds)
    inputs = busy_inputs()
    inputs.update(cpu_pct=10.0,
                  volumes=[{"drive": "D:", "free_gb": 5.0, "tier": "critical"}])
    monkeypatch.setattr(janitor_pace_io, "read_inputs", lambda settings, now, seams: inputs)
    calls = []
    monkeypatch.setattr("agentflow_loop.janitor_disk.disk_pressure",
                        lambda settings, now, seams, out, ctx: calls.append("disk_pressure"))
    monkeypatch.setattr("agentflow_loop.janitor_done_worktrees.done_worktrees",
                        lambda settings, now, seams, out, ctx: calls.append("done_worktrees"))
    janitor.janitor_pass(st, NOW, seams=SimpleNamespace())
    assert calls == ["disk_pressure", "done_worktrees"]


def test_a_pace_reader_exception_falls_back_to_the_static_config(monkeypatch, tmp_path):
    st = settings(tmp_path)
    def broken(settings, now, seams):
        raise RuntimeError("probe exploded")
    monkeypatch.setattr(janitor_pace_io, "read_inputs", broken)
    out = janitor.janitor_pass(st, NOW, seams=SimpleNamespace())
    assert "pace" not in out
    assert out["errors"] == ["pace: probe exploded"]
    rows = pass_rows(st)
    assert rows[-1]["pass_budget_s"] == 90 and "pace" not in rows[-1]


def test_preview_never_reads_or_applies_pace(monkeypatch, tmp_path):
    st = settings(tmp_path)
    calls = []
    def reader(settings, now, seams):
        calls.append(1)
        return busy_inputs()
    monkeypatch.setattr(janitor_pace_io, "read_inputs", reader)
    out = janitor.janitor_pass(st, NOW, dry_run=True, seams=SimpleNamespace())
    assert calls == [] and "pace" not in out
    assert pass_rows(st) == []


def test_pace_unset_leaves_a_live_pass_without_pace_keys(tmp_path):
    st = settings(tmp_path, pace_cfg=False)
    out = janitor.janitor_pass(st, NOW, seams=SimpleNamespace())
    assert "pace" not in out and "deferred" not in out
    row = pass_rows(st)[-1]
    assert "pace" not in row and "pace_line" not in row


def test_a_failure_after_apply_leaves_the_pass_fully_static(monkeypatch, tmp_path):
    """The wiring commits the paced config only when every pace step worked."""
    from agentflow_loop import janitor_pace_apply
    st = settings(tmp_path, kinds=all_kind_toggles(ledgers=True, done_worktrees=True))
    monkeypatch.setattr(janitor_pace_io, "read_inputs", lambda settings, now, seams: busy_inputs())

    def broken_line(*args, **kwargs):
        raise RuntimeError("line exploded")
    monkeypatch.setattr(janitor_pace_apply, "line", broken_line)
    ran = []
    monkeypatch.setattr("agentflow_loop.janitor_done_worktrees.done_worktrees",
                        lambda settings, now, seams, out, ctx: ran.append("done_worktrees"))
    out = janitor.janitor_pass(st, NOW, seams=SimpleNamespace())
    assert out["errors"] == ["pace: line exploded"]
    assert "pace" not in out and "deferred" not in out
    assert ran == ["done_worktrees"]                  # heavy kind NOT paced away
    row = pass_rows(st)[-1]
    assert row["pass_budget_s"] == 90 and "pace" not in row


def test_wired_pass_uses_the_paced_pass_budget_and_trash_cap(monkeypatch, tmp_path):
    st = settings(tmp_path, kinds=all_kind_toggles(ledgers=True))
    st.janitor["dry_run"] = False
    monkeypatch.setattr(janitor_pace_io, "read_inputs", lambda settings, now, seams: busy_inputs())
    seen = {}

    def spy(settings, now, cfg=None, **kwargs):
        seen["cap"] = cfg["purge_max_folders"]
        return [], []
    monkeypatch.setattr("agentflow_loop.janitor_trash.purge_trash", spy)
    st.janitor["purge_max_folders"] = 5
    janitor.janitor_pass(st, NOW, seams=SimpleNamespace())
    assert seen["cap"] == 1
    assert pass_rows(st)[-1]["pass_budget_s"] == 45


def test_apply_never_lifts_a_small_or_absent_static_kind_share():
    busy = pace("busy", 45, heavy=False,
                scale={"cheap": 0.5, "walk": 0.0, "heavy": 0.0})
    base = cfg(kind_budget_s={"ledgers": 5, "verify_dirs": 8, "done_worktrees": 0,
                              "future_kind": None})
    cfg2, _, _ = apply(base, busy, ["ledgers", "verify_dirs", "done_worktrees", "future_kind"])
    shares = cfg2["kind_budget_s"]
    assert shares["ledgers"] <= 5 and shares["verify_dirs"] <= 8
    assert shares["done_worktrees"] == 0 and shares["future_kind"] is None   # no cap stays no cap
    normal = pace("normal", 90)
    cfg3, _, _ = apply(base, normal, ["ledgers", "verify_dirs"])
    assert cfg3["kind_budget_s"] == base["kind_budget_s"]
    quiet = pace("quiet", 180, scale={"cheap": 1.0, "walk": 2.0, "heavy": 1.0})
    cfg4, _, _ = apply(base, quiet, ["ledgers", "verify_dirs"])
    assert cfg4["kind_budget_s"]["verify_dirs"] == 16          # walk class may double


def test_small_static_pass_budget_stays_small_in_a_busy_wired_pass(monkeypatch, tmp_path):
    st = settings(tmp_path)
    st.janitor["pass_budget_s"] = 10
    inputs = busy_inputs()
    inputs["cpu_pct"] = 95.0
    monkeypatch.setattr(janitor_pace_io, "read_inputs", lambda settings, now, seams: inputs)
    out = janitor.janitor_pass(st, NOW, seams=SimpleNamespace())
    assert out["pace"].startswith("pace: busy") and "budget 10s of 10s" in out["pace"]
    assert pass_rows(st)[-1]["pass_budget_s"] == 10


def test_pace_probe_time_is_charged_to_the_pass_budget(monkeypatch, tmp_path):
    """A slow reader (PowerShell volume read) must eat into the paced budget."""
    st = settings(tmp_path, kinds=all_kind_toggles(ledgers=True))
    ticks = {"t": 100.0}

    def clock():
        return ticks["t"]

    def slow_reader(settings, now, seams):
        ticks["t"] += 50.0                          # 50 s read against a 45 s paced budget
        return busy_inputs()
    monkeypatch.setattr(janitor_pace_io, "read_inputs", slow_reader)
    out = janitor.janitor_pass(st, NOW, seams=SimpleNamespace(), clock=clock)
    assert out["pace"].startswith("pace: busy")
    assert "ledgers: pass budget spent" in out["deferred"]
    row = pass_rows(st)[-1]
    assert row["elapsed_s"] >= 50.0
    assert any(d.startswith("pass: 50.0s > 45s") for d in out["over_budget"])


def test_a_flag_off_install_never_touches_the_pace_modules(monkeypatch, tmp_path):
    st = settings(tmp_path, pace_cfg=False)
    monkeypatch.setattr(janitor_pace_io, "read_inputs",
                        lambda *a: (_ for _ in ()).throw(AssertionError("must not run")))
    out = janitor.janitor_pass(st, NOW, seams=SimpleNamespace())
    assert out["errors"] == [] and "pace" not in out
