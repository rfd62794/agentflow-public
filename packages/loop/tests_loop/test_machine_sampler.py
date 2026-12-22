"""machine_sampler: the per-cycle whole-machine snapshot
(Machine_Sampler_Directive).

Every OS read sits behind the `seams` namespace, so these run on synthetic
process tables and a step clock - no real processes, no real clock, no real
machine.
"""

import json
import os
from datetime import datetime, timedelta
from types import SimpleNamespace

from agentflow_loop import machine_sampler as ms
from agentflow_loop import machine_sampler_io as msio

NOW = datetime(2026, 10, 11, 12, 0, 0).astimezone()


def _entry(ppid, exe, rss, cpu):
    return {"ppid": ppid, "exe_base": exe, "path": None,
            "rss_mb": rss, "cpu_time_ms": cpu}


def snap(*rows):
    """A synthetic process table: (pid, ppid, exe_base, rss_mb, cpu_time_ms)."""
    return {pid: _entry(ppid, exe, rss, cpu)
            for pid, ppid, exe, rss, cpu in rows}


class Clock:
    """A monotonic clock stepping a fixed amount per call - cycle_ms and the
    cpu-delta wall time both read it."""
    def __init__(self, step=0.05):
        self.t = 0.0
        self.step = step

    def __call__(self):
        self.t += self.step
        return self.t


def seams(snapshots, *, stats=None, paths=None, mem=(16000.0, 8000.0),
          sys_t=None, windows=None, cmdlines=None, gpu=None, clock=None):
    """A seams namespace over synthetic snapshots: each snapshot() call pops
    the next table, the last repeats. calls counts the optional readers."""
    seq = [dict(s) for s in snapshots] or [{}]
    calls = {"cmdlines": 0, "gpu": 0, "windows": 0}

    def snapshot():
        table = seq.pop(0) if len(seq) > 1 else seq[0]
        return {int(p): dict(e) for p, e in table.items()}

    def _chrome_cmdlines():
        calls["cmdlines"] += 1
        return cmdlines() if callable(cmdlines) else cmdlines

    def _gpu():
        calls["gpu"] += 1
        return gpu() if callable(gpu) else gpu

    def _chrome_windows(pids):
        calls["windows"] += 1
        return windows(pids) if callable(windows) else windows

    return SimpleNamespace(
        snapshot=snapshot,
        proc_stats=stats or (lambda pid: {"rss_mb": 0.0, "cpu_ms": 0.0}),
        exe_path=paths or (lambda pid: None),
        mem_totals=lambda: mem() if callable(mem) else mem,
        system_times=lambda: sys_t() if callable(sys_t) else sys_t,
        chrome_windows=_chrome_windows, chrome_cmdlines=_chrome_cmdlines,
        gpu=_gpu, clock=clock or Clock(), calls=calls)


def st(tmp_path, profile=None, power_cfg=None):
    return SimpleNamespace(state_dir=tmp_path, profile=profile or {},
                           power=power_cfg or {})


def _groups(row):
    return {g["app"]: g for g in row["groups"]}


# --- grouping, categories, rollup -------------------------------------------

def test_groups_by_exe_with_category_and_counts(tmp_path):
    s = seams([snap((1, 0, "chrome.exe", 100.0, 0.0),
                    (2, 1, "chrome.exe", 200.0, 0.0),
                    (3, 0, "code.exe", 50.0, 0.0),
                    (4, 0, "secretproject.exe", 10.0, 0.0))])
    res = ms.run_cycle(st(tmp_path), s, NOW)
    assert res["status"] == "ok"
    groups = _groups(res["row"])
    assert groups["chrome.exe"]["cat"] == "browser"
    assert groups["chrome.exe"]["n"] == 2
    assert groups["chrome.exe"]["rss_mb"] == 300.0
    assert groups["code.exe"]["cat"] == "ide"
    assert groups["other"]["cat"] == "other" and groups["other"]["n"] == 1
    assert "secretproject.exe" not in json.dumps(res["row"])


def test_unmapped_exe_names_are_never_stored(tmp_path):
    s = seams([snap((1, 0, "secretproject.exe", 10.0, 0.0),
                    (2, 0, "oddtool.exe", 5.0, 0.0))])
    res = ms.run_cycle(st(tmp_path), s, NOW)
    text = json.dumps(res["row"])
    assert "secretproject" not in text and "oddtool" not in text
    assert _groups(res["row"])["other"]["n"] == 2


def test_category_override_via_profile_apps(tmp_path):
    s = seams([snap((1, 0, "odd.exe", 5.0, 0.0))])
    settings = st(tmp_path, profile={"apps": {"odd.exe": "media"}})
    res = ms.run_cycle(settings, s, NOW)
    assert res["row"]["groups"][0]["cat"] == "media"


def test_game_by_process_name_and_by_dir(tmp_path):
    game_dir = tmp_path / "steam" / "common"
    game_dir.mkdir(parents=True)
    rows = [(1, 0, "mygame.exe", 500.0, 0.0), (2, 0, "odd.exe", 5.0, 0.0)]
    s = seams([snap(*rows)],
              paths=lambda pid: str(game_dir / "odd.exe") if pid == 2 else None)
    settings = st(tmp_path, power_cfg={"game_processes": ["mygame.exe"],
                                       "game_dirs": [str(game_dir)]})
    res = ms.run_cycle(settings, s, NOW)
    groups = _groups(res["row"])
    assert groups["mygame.exe"]["cat"] == "game"
    assert groups["odd.exe"]["cat"] == "game"      # path under game_dirs
    # the path was compared in memory and discarded - never stored
    assert str(game_dir) not in json.dumps(res["row"]).replace("\\\\", "\\")


def test_top12_groups_roll_into_other(tmp_path):
    rows = [(i, 0, f"app{i:02}.exe", float(i), 0.0) for i in range(1, 16)]
    overrides = {f"app{i:02}.exe": "media" for i in range(1, 16)}
    s = seams([snap(*rows)])
    res = ms.run_cycle(st(tmp_path, profile={"apps": overrides}), s, NOW)
    groups = res["row"]["groups"]
    assert len(groups) == 13                        # top 12 + the other rollup
    other = groups[-1]
    assert other["app"] == "other" and other["n"] == 3
    names = json.dumps(groups)
    assert "app15.exe" in names and "app04.exe" in names   # rss-desc top 12
    assert "app01.exe" not in names                        # rolled off, name dropped


def test_other_is_machine_total_minus_classified(tmp_path):
    s = seams([snap((1, 0, "chrome.exe", 100.0, 0.0),
                    (2, 0, "odd.exe", 5.0, 0.0))], mem=(16000.0, 8000.0))
    res = ms.run_cycle(st(tmp_path), s, NOW)
    other = _groups(res["row"])["other"]
    assert other["rss_mb"] == 8000.0 - 100.0        # used - kept groups' rss
    assert other["n"] == 1


# --- cpu deltas and totals ---------------------------------------------------

def test_cpu_delta_between_cycles(tmp_path):
    c1 = snap((1, 0, "chrome.exe", 100.0, 5000.0))
    c2 = snap((1, 0, "chrome.exe", 100.0, 25000.0))
    s = seams([c1, c2], clock=Clock(step=10.0))
    state = ms.new_state()
    r1 = ms.run_cycle(st(tmp_path), s, NOW, state)
    assert r1["row"]["groups"][0]["cpu"] == 0.0     # first cycle: no delta
    r2 = ms.run_cycle(st(tmp_path), s, NOW, state)
    cores = os.cpu_count() or 1
    exp = round(100.0 * (20000.0 / 1000.0) / (3 * 10.0) / cores, 1)
    assert r2["row"]["groups"][0]["cpu"] == exp > 0


def test_total_cpu_from_system_counter_delta(tmp_path):
    times = iter([(40, 100), (60, 200)])
    s = seams([snap((1, 0, "chrome.exe", 10.0, 0.0)),
               snap((1, 0, "chrome.exe", 10.0, 0.0))],
              sys_t=lambda: next(times))
    state = ms.new_state()
    r1 = ms.run_cycle(st(tmp_path), s, NOW, state)
    assert r1["row"]["total"]["cpu"] == 0.0
    r2 = ms.run_cycle(st(tmp_path), s, NOW, state)
    assert r2["row"]["total"]["cpu"] == 80.0        # 1 - 20/100
    assert r2["row"]["total"]["ram_used_mb"] == 8000.0
    assert r2["row"]["total"]["ram_free_mb"] == 8000.0


def test_per_pid_stats_filled_only_for_classified(tmp_path):
    asked = []

    def stats(pid):
        asked.append(pid)
        return {"rss_mb": 42.0, "cpu_ms": 100.0}

    rows = [(1, 0, "chrome.exe", None, None), (2, 0, "odd.exe", None, None)]
    s = seams([{1: _entry(0, "chrome.exe", None, None),
                2: _entry(0, "odd.exe", None, None)}], stats=stats)
    res = ms.run_cycle(st(tmp_path), s, NOW)
    assert asked == [1]                     # the 'other' pid was never opened
    assert _groups(res["row"])["chrome.exe"]["rss_mb"] == 42.0


# --- the chrome block --------------------------------------------------------

_CHROME_ROWS = [(100, 1, "chrome.exe", 500.0, 0.0),    # browser: parent not chrome
                (101, 100, "chrome.exe", 200.0, 0.0),  # renderer
                (102, 100, "chrome.exe", 100.0, 0.0),  # gpu-process
                (103, 100, "chrome.exe", 50.0, 0.0),   # utility
                (104, 100, "chrome.exe", 50.0, 0.0)]   # renderer

_CHROME_CMDS = {100: "", 101: "x --type=renderer", 102: "x --type=gpu-process",
                103: "x --type=utility", 104: "x --type=renderer"}


def test_chrome_roles_windows_and_tab_proxy(tmp_path):
    s = seams([snap(*_CHROME_ROWS)], cmdlines=lambda: _CHROME_CMDS,
              windows=lambda pids: 3)
    state = ms.new_state()
    res = ms.run_cycle(st(tmp_path), s, NOW, state)
    ch = res["row"]["chrome"]
    assert ch == {"browser": 1, "child": 4, "gpu_proc": 1, "windows": 3,
                  "tab_proxy": 2, "automation": 0}
    # fixed_overhead learned: 4 children - 2 renderers = 2 -> proxy 4-2 = 2
    assert state.chrome["overhead"] == 2
    assert s.calls["cmdlines"] == 1                    # resolved this cycle


def test_chrome_between_resolved_cycles(tmp_path):
    s = seams([snap(*_CHROME_ROWS), snap(*_CHROME_ROWS)],
              cmdlines=lambda: _CHROME_CMDS)
    state = ms.new_state()
    ms.run_cycle(st(tmp_path), s, NOW, state)
    res = ms.run_cycle(st(tmp_path), s, NOW, state)
    assert s.calls["cmdlines"] == 1            # the command line was read once
    ch = res["row"]["chrome"]
    assert ch["gpu_proc"] == 1 and ch["tab_proxy"] == 2   # learned values carry


def test_chrome_automation_excluded_from_user_counts(tmp_path):
    rows = [(100, 1, "chrome.exe", 100.0, 0.0),    # the user's browser
            (101, 100, "chrome.exe", 50.0, 0.0),   # its renderer
            (200, 9, "chrome.exe", 80.0, 0.0),     # an agent's automation root
            (201, 200, "chrome.exe", 40.0, 0.0)]   # its child (no flag, ancestry)
    cmd = {100: "", 101: "x --type=renderer",
           200: "x --remote-debugging-pipe=1", 201: "x --type=renderer"}
    s = seams([snap(*rows)], cmdlines=lambda: cmd)
    res = ms.run_cycle(st(tmp_path), s, NOW)
    ch = res["row"]["chrome"]
    assert ch["browser"] == 1 and ch["child"] == 1
    assert ch["automation"] == 2


def test_no_chrome_pids_means_no_chrome_block(tmp_path):
    s = seams([snap((1, 0, "code.exe", 10.0, 0.0))])
    res = ms.run_cycle(st(tmp_path), s, NOW)
    assert "chrome" not in res["row"] and s.calls["cmdlines"] == 0


# --- the gpu block -----------------------------------------------------------

def test_gpu_block_only_with_flag_and_game(tmp_path):
    rows = [(1, 0, "mygame.exe", 100.0, 0.0)]
    power_cfg = {"game_processes": ["mygame.exe"], "game_dirs": []}
    reading = {"util": 55.0, "vram_mb": 7800.0}
    s = seams([snap(*rows)], gpu=lambda: reading)
    res = ms.run_cycle(st(tmp_path, profile={"gpu": True},
                          power_cfg=power_cfg), s, NOW)
    assert res["row"]["gpu"] == {"util": 55.0, "vram_mb": 7800.0}
    assert s.calls["gpu"] == 1

    off = seams([snap(*rows)], gpu=lambda: reading)
    res = ms.run_cycle(st(tmp_path, power_cfg=power_cfg), off, NOW)
    assert "gpu" not in res["row"] and off.calls["gpu"] == 0   # flag defaults off

    nogame = seams([snap((1, 0, "code.exe", 10.0, 0.0))], gpu=lambda: reading)
    res = ms.run_cycle(st(tmp_path, profile={"gpu": True}), nogame, NOW)
    assert "gpu" not in res["row"] and nogame.calls["gpu"] == 0


def test_machine_sampler_gpu_gate_closed_never_invokes_nvidia_smi(monkeypatch):
    monkeypatch.setattr(msio.device_power, "gpu_probe_allowed", lambda: False)
    calls = []
    monkeypatch.setattr(msio.shutil, "which",
                        lambda name: calls.append(("which", name)) or "x")
    monkeypatch.setattr(msio.subprocess, "run",
                        lambda *a, **k: calls.append(("run", a))
                        or SimpleNamespace(returncode=0, stdout="55, 7800\n"))
    assert msio._gpu() is None
    assert calls == []


def test_machine_sampler_gpu_gate_open_keeps_the_csv_parse(monkeypatch):
    monkeypatch.setattr(msio.device_power, "gpu_probe_allowed", lambda: True)
    monkeypatch.setattr(msio.shutil, "which", lambda name: "x")
    monkeypatch.setattr(msio.subprocess, "run",
                        lambda *a, **k: SimpleNamespace(returncode=0,
                                                        stdout="55, 7800\n"))
    assert msio._gpu() == {"util": 55.0, "vram_mb": 7800.0}


# --- lifecycle: paused, low, overhead backoff, slow-cycle skip ---------------

def test_paused_records_nothing(tmp_path):
    (tmp_path / "power.json").write_text('{"mode": "paused"}',
                                         encoding="utf-8")
    s = seams([snap((1, 0, "chrome.exe", 5.0, 0.0))])
    res = ms.run_cycle(st(tmp_path), s, NOW)
    assert res == {"status": "paused", "next_interval_s": 30.0}
    assert not (tmp_path / "machine-samples.jsonl").exists()


def test_low_doubles_the_next_interval(tmp_path):
    (tmp_path / "power.json").write_text('{"mode": "low"}', encoding="utf-8")
    s = seams([snap((1, 0, "chrome.exe", 5.0, 0.0))])
    res = ms.run_cycle(st(tmp_path), s, NOW)
    assert res["status"] == "ok" and res["next_interval_s"] == 60.0


def test_interval_floor_is_10(tmp_path):
    s = seams([snap((1, 0, "chrome.exe", 5.0, 0.0))])
    res = ms.run_cycle(st(tmp_path, profile={"interval_s": 2}), s, NOW)
    assert res["next_interval_s"] >= 10.0


def test_overhead_backoff_doubles_the_interval(tmp_path):
    s = seams([snap((1, 0, "odd.exe", 5.0, 0.0))], clock=Clock(step=0.5))
    res = ms.run_cycle(st(tmp_path), s, NOW)
    # ~1 s of clock per cycle over a 30 s interval = ~3.3% > 1.0% -> doubled
    assert res["next_interval_s"] == 60.0


def test_overhead_backoff_is_capped_at_300(tmp_path):
    s = seams([snap((1, 0, "odd.exe", 5.0, 0.0))], clock=Clock(step=2.5))
    res = ms.run_cycle(st(tmp_path, profile={"interval_s": 200}), s, NOW)
    # ~5 s of clock per cycle over 200 s = ~2.5% > 1.0% -> 400, capped at 300
    assert res["next_interval_s"] == 300.0


def test_a_slow_cycle_skips_the_optional_readers_next_cycle(tmp_path):
    rows = [(100, 1, "chrome.exe", 100.0, 0.0),
            (101, 100, "chrome.exe", 50.0, 0.0)]
    s = seams([snap(*rows), snap(*rows)], cmdlines=lambda: _CHROME_CMDS,
              clock=Clock(step=2.0))         # >1500 ms per cycle
    state = ms.new_state()
    ms.run_cycle(st(tmp_path), s, NOW, state)
    assert state.skip_optional is True
    assert s.calls["cmdlines"] == 1           # cycle 0 resolved roles normally
    state.cycles = 10                         # a cycle that WOULD resolve roles
    ms.run_cycle(st(tmp_path), s, NOW, state)
    assert s.calls["cmdlines"] == 1           # skipped: the reader never ran


# --- the row, the ledger, rotation, fail-soft ---------------------------------

def test_row_shape_and_size(tmp_path):
    s = seams([snap(*_CHROME_ROWS)], cmdlines=lambda: _CHROME_CMDS,
              windows=lambda pids: 3)
    res = ms.run_cycle(st(tmp_path), s, NOW)
    row = res["row"]
    assert set(row) == {"cycle_ms", "total", "groups", "chrome"}
    assert len(json.dumps(row).encode("utf-8")) < 1536      # under 1.5 KB


def test_ledger_line_has_v_and_ts(tmp_path):
    ms.run_cycle(st(tmp_path), seams([snap((1, 0, "chrome.exe", 5.0, 0.0))]),
                 NOW)
    lines = (tmp_path / "machine-samples.jsonl").read_text(
        encoding="utf-8").splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["v"] == 1 and rec["ts"].startswith("2026-10-11")
    assert "cycle_ms" in rec and "groups" in rec


def test_rotate_drops_lines_older_than_seven_days(tmp_path):
    path = tmp_path / "machine-samples.jsonl"
    old = (NOW - timedelta(days=10)).isoformat(timespec="seconds")
    new = NOW.isoformat(timespec="seconds")
    path.write_text(json.dumps({"v": 1, "ts": old}) + "\n"
                    + json.dumps({"v": 1, "ts": new}) + "\n" + "garbage\n",
                    encoding="utf-8")
    out = ms.rotate(tmp_path, NOW)
    assert out == {"kept": 1, "dropped": 2}
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["ts"] == new


def test_a_raising_reader_is_error_not_exception(tmp_path):
    def boom():
        raise RuntimeError("reader exploded with a C:\\secret\\path")

    s = SimpleNamespace(snapshot=boom, clock=Clock())
    res = ms.run_cycle(st(tmp_path), s, NOW)
    assert res["status"] == "error" and "row" not in res
    assert "secret" not in json.dumps(res)
    assert not (tmp_path / "machine-samples.jsonl").exists()


# --- serve and the cli ---------------------------------------------------------

def test_serve_exits_at_once_when_not_enabled(tmp_path):
    out = []
    rc = ms.serve(st(tmp_path), seams=seams([snap((1, 0, "app.exe", 1.0, 0.0))]),
                  out=out.append)
    assert rc == 0 and out and "enabled" in out[0]
    assert not (tmp_path / "machine-samples.jsonl").exists()


def test_serve_runs_cycles_and_honours_paused(tmp_path):
    (tmp_path / "power.json").write_text('{"mode": "paused"}',
                                         encoding="utf-8")
    sleeps = []
    settings = st(tmp_path, profile={"enabled": True})
    s = seams([snap((1, 0, "app.exe", 1.0, 0.0))])
    rc = ms.serve(settings, seams=s, sleep=sleeps.append,
                  out=lambda m: None, iterations=3)
    assert rc == 0 and sleeps == [30.0, 30.0]
    assert not (tmp_path / "machine-samples.jsonl").exists()   # paused: nothing


def test_cli_once_prints_a_scrubbed_row(tmp_path, monkeypatch, capsys):
    from agentflow_loop import machine_sampler_io
    from agentflow_loop.cli_commands import machine_sample
    fake = seams([snap((1, 0, "chrome.exe", 10.0, 0.0),
                       (2, 0, "secretproject.exe", 5.0, 0.0))])
    monkeypatch.setattr(machine_sampler_io, "default_seams", lambda: fake)
    monkeypatch.setattr(machine_sample, "load_settings", lambda: st(tmp_path))
    assert machine_sample.dispatch(SimpleNamespace(once=True)) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["groups"] and "secretproject.exe" not in json.dumps(printed)


def test_adaptive_low_band_doubles_the_next_interval_like_low(tmp_path):
    """The recorded name is `adaptive`; the band in force decides - adaptive(low)
    samples like low, adaptive(normal) like normal."""
    s = seams([snap((1, 0, "chrome.exe", 5.0, 0.0))])
    (tmp_path / "power.json").write_text(
        '{"mode": "adaptive", "effective": "low"}', encoding="utf-8")
    assert ms.run_cycle(st(tmp_path), s, NOW)["next_interval_s"] == 60.0
    (tmp_path / "power.json").write_text(
        '{"mode": "adaptive", "effective": "normal"}', encoding="utf-8")
    s = seams([snap((1, 0, "chrome.exe", 5.0, 0.0))])
    assert ms.run_cycle(st(tmp_path), s, NOW)["next_interval_s"] == 30.0
