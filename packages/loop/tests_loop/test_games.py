"""games.py: game detection for the gaming power mode.

Every probe is seam-injected here; the real seam bodies are faked one boundary
out (subprocess.run, shutil.which, os.name) so nothing touches the machine.
"""

import json
import os
import subprocess
from types import SimpleNamespace

from agentflow_loop import games


def settings(power=None):
    return SimpleNamespace(power=dict(power or {}))


def seams(**kw):
    base = dict(notification_state=lambda: None,
                processes=lambda: [],
                gpu_pct=lambda: None)
    base.update(kw)
    return SimpleNamespace(**base)


# --- probe (a): the foreground-notification state -------------------------------

def test_d3d_fullscreen_quns_detects():
    active, reason = games.game_active(settings(), seams(notification_state=lambda: 3))
    assert active and reason == "fullscreen (QUNS=3)"


def test_quns_busy_is_not_a_game():
    # QUNS_BUSY (2) is set by any fullscreen window - a maximised terminal tripped
    # auto-gaming on 2026-09-25 23:40 and throttled the laptop all night.
    assert games.game_active(settings(), seams(notification_state=lambda: 2)) ==         (False, "no signal")


def test_other_quns_values_and_an_unavailable_probe_do_not_detect():
    for quns in (0, 1, 4, None):
        assert games.game_active(settings(), seams(notification_state=lambda: quns)) == \
            (False, "no signal")


def test_a_raising_notification_probe_is_not_detected():
    def boom():
        raise OSError("no shell32")
    assert games.game_active(settings(), seams(notification_state=boom)) == \
        (False, "no signal")


# --- probe (b): process name / install dir match ---------------------------------

def test_a_configured_process_name_detects_case_insensitively():
    st = settings(power={"game_processes": ["EldenRing.exe"]})
    sm = seams(processes=lambda: [("chrome.exe", "C:/chrome/chrome.exe"),
                                  ("eldenring.exe", "C:/games/eldenring.exe")])
    active, reason = games.game_active(st, sm)
    assert active and "eldenring.exe" in reason and "game_processes" in reason


def test_an_exe_under_a_live_game_dir_detects(tmp_path):
    common = tmp_path / "steamapps" / "common"
    common.mkdir(parents=True)
    st = settings(power={"game_dirs": [str(common)]})
    sm = seams(processes=lambda: [("hl3.exe", str(common / "hl3" / "hl3.exe"))])
    active, reason = games.game_active(st, sm)
    assert active and "game_dirs" in reason and "hl3.exe" in reason


def test_a_configured_dir_that_does_not_exist_matches_nothing(tmp_path):
    st = settings(power={"game_dirs": [str(tmp_path / "not-here")]})
    sm = seams(processes=lambda: [("hl3.exe", str(tmp_path / "not-here" / "hl3.exe"))])
    assert games.game_active(st, sm) == (False, "no signal")


def test_a_sibling_dir_that_shares_a_prefix_does_not_match(tmp_path):
    steamapps = tmp_path / "steamapps"
    common = steamapps / "common"
    common.mkdir(parents=True)
    (steamapps / "commonBackup").mkdir()
    st = settings(power={"game_dirs": [str(common)]})
    sm = seams(processes=lambda: [
        ("x.exe", str(steamapps / "commonBackup" / "x.exe")),
    ])
    assert games.game_active(st, sm) == (False, "no signal")


def test_a_real_child_of_a_live_game_dir_still_matches(tmp_path):
    common = tmp_path / "steamapps" / "common"
    common.mkdir(parents=True)
    st = settings(power={"game_dirs": [str(common)]})
    sm = seams(processes=lambda: [
        ("game.exe", str(common / "Game" / "game.exe")),
    ])
    active, reason = games.game_active(st, sm)
    assert active and "game_dirs" in reason and "game.exe" in reason


def test_a_case_only_difference_still_matches(tmp_path):
    """Matching follows the platform's path case rule (os.path.normcase): where
    paths fold case (Windows) a case-only difference is the same directory and
    matches; where they do not, it names a different directory and must not."""
    folds_case = os.path.normcase("A") == os.path.normcase("a")
    common = tmp_path / "steamapps" / "common"
    common.mkdir(parents=True)
    st = settings(power={"game_dirs": [str(common).upper()]})
    sm = seams(processes=lambda: [
        ("game.exe", str(common / "Game" / "game.exe").lower()),
    ])
    active, reason = games.game_active(st, sm)
    if folds_case:
        assert active and "game_dirs" in reason and "game.exe" in reason
    else:
        assert (active, reason) == (False, "no signal")


def test_no_name_and_no_dir_match_is_no_signal(tmp_path):
    common = tmp_path / "common"
    common.mkdir()
    st = settings(power={"game_processes": ["eldenring.exe"], "game_dirs": [str(common)]})
    sm = seams(processes=lambda: [("chrome.exe", "C:/chrome/chrome.exe"),
                                  ("setup.exe", str(common.parent / "setup.exe"))])
    assert games.game_active(st, sm) == (False, "no signal")


def test_a_raising_process_probe_is_not_detected():
    def boom():
        raise subprocess.TimeoutExpired("powershell", 30)
    assert games.game_active(settings(), seams(processes=boom)) == (False, "no signal")


def test_the_process_scan_is_cached_for_30_seconds(monkeypatch):
    """The CIM query is a real PowerShell subprocess and the liveness tick asks
    far more often than a game's running state changes - a fresh scan is
    reused instead of re-shelling out every tick (Small_Fixes_5 (d))."""
    games._proc_cache.at = None                       # module state from another test
    calls = []
    monkeypatch.setattr(games, "_processes",
                        lambda: calls.append(1) or [("x.exe", "C:/x/x.exe")])
    now = [1000.0]
    sm = seams(processes=lambda: games._processes_cached(clock=lambda: now[0]))
    st = settings(power={"game_processes": ["x.exe"]})
    assert games.game_active(st, sm)[0] is True
    assert games.game_active(st, sm)[0] is True       # same window: no second scan
    assert len(calls) == 1
    now[0] += games.PROCESS_SCAN_CACHE_S + 1          # past the window: rescan
    assert games.game_active(st, sm)[0] is True
    assert len(calls) == 2
    games._proc_cache.at = None


def test_default_seams_uses_the_cached_process_scan():
    assert games.default_seams().processes is games._processes_cached


# --- probe (c): GPU utilization ---------------------------------------------------

def test_gpu_over_the_threshold_detects_and_names_the_numbers():
    st = settings(power={"game_gpu_pct": 70})
    assert games.game_active(st, seams(gpu_pct=lambda: 82.0)) == \
        (True, "gpu 82% >= 70%")


def test_gpu_under_the_threshold_or_unmeasured_does_not_detect():
    st = settings(power={"game_gpu_pct": 70})
    assert games.game_active(st, seams(gpu_pct=lambda: 41.0)) == (False, "no signal")
    assert games.game_active(st, seams(gpu_pct=lambda: None)) == (False, "no signal")


def test_a_raising_or_unparsable_gpu_probe_is_not_detected():
    def boom():
        raise OSError("nvidia-smi exploded")
    assert games.game_active(settings(), seams(gpu_pct=boom)) == (False, "no signal")
    assert games.game_active(settings(), seams(gpu_pct=lambda: "lots")) == \
        (False, "no signal")


# --- the real seam bodies, faked one boundary out ---------------------------------

def _run_result(stdout="", returncode=0):
    return SimpleNamespace(returncode=returncode, stdout=stdout)


def _gpu_gate(monkeypatch, allowed=True):
    monkeypatch.setattr(games.device_power, "gpu_probe_allowed", lambda: allowed)


def test_notification_state_is_none_off_windows(monkeypatch):
    monkeypatch.setattr(games.os, "name", "posix")
    assert games._notification_state() is None


def test_processes_is_empty_on_a_bad_exit_bad_json_or_timeout(monkeypatch):
    monkeypatch.setattr(games.subprocess, "run", lambda *a, **k: _run_result("", 1))
    assert games._processes() == []
    monkeypatch.setattr(games.subprocess, "run", lambda *a, **k: _run_result("{not json"))
    assert games._processes() == []

    def timeout(*a, **k):
        raise subprocess.TimeoutExpired("powershell", 30)
    monkeypatch.setattr(games.subprocess, "run", timeout)
    assert games._processes() == []


def test_processes_parses_the_cim_json(monkeypatch):
    rows = [{"Name": "steam.exe", "ExecutablePath": "C:/x/steam.exe"},
            {"Name": "noexe.exe", "ExecutablePath": None}]
    monkeypatch.setattr(games.subprocess, "run",
                        lambda *a, **k: _run_result(json.dumps(rows)))
    assert games._processes() == [("steam.exe", "C:/x/steam.exe"), ("noexe.exe", "")]
    # a single row comes back as a bare dict, not a list
    monkeypatch.setattr(games.subprocess, "run",
                        lambda *a, **k: _run_result(json.dumps(rows[0])))
    assert games._processes() == [("steam.exe", "C:/x/steam.exe")]


def test_gpu_pct_is_none_without_nvidia_smi(monkeypatch):
    _gpu_gate(monkeypatch)
    monkeypatch.setattr(games.shutil, "which", lambda name: None)
    assert games._gpu_pct() is None


def test_gpu_pct_gate_closed_never_invokes_nvidia_smi(monkeypatch):
    _gpu_gate(monkeypatch, allowed=False)
    calls = []
    monkeypatch.setattr(games.shutil, "which",
                        lambda name: calls.append(("which", name)) or "x")
    monkeypatch.setattr(games.subprocess, "run",
                        lambda *a, **k: calls.append(("run", a)) or _run_result("82\n"))
    assert games._gpu_pct() is None
    assert calls == []


def test_gpu_pct_reads_the_first_csv_line(monkeypatch):
    _gpu_gate(monkeypatch)
    monkeypatch.setattr(games.shutil, "which", lambda name: "C:/bin/nvidia-smi.exe")
    monkeypatch.setattr(games.subprocess, "run", lambda *a, **k: _run_result("82\n"))
    assert games._gpu_pct() == 82.0


def test_gpu_pct_is_none_on_a_bad_exit_unparsable_output_or_timeout(monkeypatch):
    _gpu_gate(monkeypatch)
    monkeypatch.setattr(games.shutil, "which", lambda name: "x")
    monkeypatch.setattr(games.subprocess, "run", lambda *a, **k: _run_result("", 1))
    assert games._gpu_pct() is None
    monkeypatch.setattr(games.subprocess, "run", lambda *a, **k: _run_result("n/a\n"))
    assert games._gpu_pct() is None

    def timeout(*a, **k):
        raise subprocess.TimeoutExpired("nvidia-smi", 3)
    monkeypatch.setattr(games.subprocess, "run", timeout)
    assert games._gpu_pct() is None


def test_game_active_never_raises_when_every_probe_fails():
    def boom():
        raise RuntimeError("everything is broken")
    sm = seams(notification_state=boom, processes=boom, gpu_pct=boom)
    assert games.game_active(SimpleNamespace(), sm) == (False, "no signal")
