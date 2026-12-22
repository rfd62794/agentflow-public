"""janitor_pace_io readers: fake seams only - no real process, machine or volume
probe. The sampler ledger is tail-read, never scanned."""

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace

from agentflow_loop import janitor_pace_io
from agentflow_loop.janitor_pace_io import read_inputs

NOW = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)


def settings(tmp_path, pace=None, disk=None):
    ws = tmp_path / "ws"
    if not isinstance(ws, PureWindowsPath):
        ws.mkdir(exist_ok=True)
    return SimpleNamespace(state_dir=tmp_path / "sd", workspace=ws,
                           janitor={"pace": pace or {}, "disk": disk or {
                               "ok_gb": 20, "aggressive_gb": 15, "critical_gb": 10}})


def drive(path) -> str:
    d = str(Path(path).drive or "C:")
    return d if d.endswith(":") else d + ":"


def sample(ts, groups):
    return json.dumps({"ts": ts.isoformat(), "groups": groups})


def base_seams(**over):
    out = {"volume_reader": lambda: [], "free_ram": lambda: 16.0,
           "cpu_pct": lambda: 10.0, "on_battery": lambda: False,
           "power_mode": lambda settings, now: "normal",
           "worktrees_root": lambda: "D:/worktrees-link",
           "resolve_path": lambda path: "D:/worktrees-real" if str(path).endswith("link") else path,
           "temp_root": lambda: "E:/temp", "uv_cache_dir": lambda: "F:/uv-cache",
           "tail_file": lambda path, max_bytes: ""}
    out.update(over)
    return SimpleNamespace(**out)


def test_volumes_cover_state_workspace_real_worktree_temp_uv_and_extras(tmp_path, monkeypatch):
    if os.name != "nt":
        # Drive letters are a Windows notion: parse the fixture's "D:/..." paths
        # with Windows semantics and put state and workspace on C: so the same
        # volume-keying code is exercised, not a POSIX-only shortcut.
        monkeypatch.setattr(janitor_pace_io, "Path", PureWindowsPath)
        monkeypatch.setattr(janitor_pace_io.dp, "Path", PureWindowsPath)
        tmp_path = PureWindowsPath("C:/af-test")
    home = drive(tmp_path)
    rows = [{"drive": home, "free_gb": 30.0}, {"drive": "D:", "free_gb": 12.0},
            {"drive": "E:", "free_gb": 25.0}, {"drive": "F:", "free_gb": 5.0},
            {"drive": "G:", "free_gb": 16.0}]
    st = settings(tmp_path, pace={"volumes": ["G:/"]})
    seen = []
    def resolver(path):
        seen.append(str(path))
        return "D:/worktrees-real" if str(path).endswith("link") else path
    seams = base_seams(volume_reader=lambda: list(rows), resolve_path=resolver)
    got = read_inputs(st, NOW, seams)["volumes"]
    by_drive = {row["drive"]: row for row in got}
    assert len(got) == len(by_drive)                      # drives are de-duplicated
    assert by_drive[home]["tier"] == "ok"
    assert by_drive["D:"]["tier"] == "aggressive"        # the junction target, not its drive
    assert by_drive["E:"]["tier"] == "ok"
    assert by_drive["F:"]["tier"] == "critical"
    assert by_drive["G:"]["tier"] == "housekeeping"
    assert any(str(x).endswith("worktrees-link") for x in seen)


def test_volume_free_read_failure_is_fail_soft_but_other_inputs_survive(tmp_path):
    def bad_volumes():
        raise OSError("no table")
    seams = base_seams(volume_reader=bad_volumes)
    got = read_inputs(settings(tmp_path), NOW, seams)
    assert got["volumes"] and all(row["free_gb"] is None for row in got["volumes"])
    assert got["ram_free_gb"] == 16.0 and got["cpu_pct"] == 10.0
    assert got["power_mode"] == "normal" and got["on_battery"] is False


def test_foreground_uses_only_the_last_sampler_row_and_cpu_over_two(tmp_path):
    calls = []
    fresh = sample(NOW - timedelta(seconds=20), [
        {"cat": "game", "cpu": 2.1}, {"cat": "ide", "cpu": 2.0},
        {"cat": "browser", "cpu": 8.0}, {"cat": "harness", "cpu": 99.0},
        {"cat": "other", "cpu": 99.0}])
    old = sample(NOW - timedelta(seconds=30), [{"cat": "ide", "cpu": 90.0}])
    def tail(path, max_bytes):
        calls.append((Path(path).name, max_bytes))
        return old + "\n" + fresh + "\n"
    seams = base_seams(tail_file=tail)
    got = read_inputs(settings(tmp_path), NOW, seams)
    assert got["foreground"] == ["browser", "game"]
    assert calls == [("machine-samples.jsonl", 64 * 1024)]


def test_stale_sampler_row_does_not_count(tmp_path):
    stale = sample(NOW - timedelta(seconds=181), [{"cat": "game", "cpu": 99.0}])
    seams = base_seams(tail_file=lambda path, max_bytes: stale + "\n")
    assert read_inputs(settings(tmp_path), NOW, seams)["foreground"] is None


def test_future_corrupt_missing_or_timestampless_rows_are_unknown_not_foreground(tmp_path):
    for text in ("not json\n", "{}\n", sample(NOW + timedelta(minutes=11),
                                               [{"cat": "game", "cpu": 99}]) + "\n"):
        seams = base_seams(tail_file=lambda path, max_bytes, text=text: text)
        assert read_inputs(settings(tmp_path), NOW, seams)["foreground"] is None


def test_fresh_empty_groups_are_a_readable_empty_foreground(tmp_path):
    text = sample(NOW, [{"cat": "harness", "cpu": 80}, {"cat": "ide", "cpu": 1.0}]) + "\n"
    seams = base_seams(tail_file=lambda path, max_bytes: text)
    assert read_inputs(settings(tmp_path), NOW, seams)["foreground"] == []


def test_power_input_falls_back_to_the_effective_adaptive_band(tmp_path):
    from agentflow_loop import power
    st = settings(tmp_path)
    st.power = {"adaptive_enter_s": 0, "adaptive_exit_s": 0}
    power.set_mode(st, "adaptive", now=NOW)
    power.adaptive_step(st, {}, 3.0, 20.0, NOW)
    seams = base_seams(power_mode=None)
    got = read_inputs(st, NOW, seams)
    assert got["power_mode"] == "low"
    from agentflow_loop import janitor_pace
    paced = janitor_pace.decide(got, {})
    assert paced.level == "busy" and "power low" in paced.reasons


def test_every_reader_failure_returns_none_not_an_exception(tmp_path):
    def boom(*args):
        raise RuntimeError("broken probe")
    seams = base_seams(free_ram=boom, cpu_pct=boom, on_battery=boom,
                       power_mode=boom, volume_reader=boom,
                       worktrees_root=boom, temp_root=boom, uv_cache_dir=boom,
                       tail_file=boom)
    got = read_inputs(settings(tmp_path), NOW, seams)
    assert got["ram_free_gb"] is None and got["cpu_pct"] is None
    assert got["power_mode"] is None and got["on_battery"] is None
    assert got["foreground"] is None
    assert got["now"] == NOW


def test_the_default_tail_reads_at_most_64kb_from_a_large_file(tmp_path):
    path = tmp_path / "machine-samples.jsonl"
    first = sample(NOW - timedelta(days=1), [{"cat": "game", "cpu": 99}])
    pad = "x" * (70 * 1024)
    last = sample(NOW, [{"cat": "ide", "cpu": 9}])
    path.write_text(first + "\n" + pad + "\n" + last + "\n", encoding="utf-8")
    text = janitor_pace_io.default_tail(path)
    assert len(text.encode("utf-8")) <= 64 * 1024
    assert "x" * 1000 not in text and last in text


def test_a_row_slightly_in_the_future_is_clock_skew_not_stale(tmp_path):
    text = sample(NOW + timedelta(seconds=30), [{"cat": "game", "cpu": 99}]) + "\n"
    seams = base_seams(tail_file=lambda path, max_bytes, text=text: text)
    assert read_inputs(settings(tmp_path), NOW, seams)["foreground"] == ["game"]
