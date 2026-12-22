"""The Chrome zombie-session watchdog (Chrome_Watchdog_Browser_Leak_Directive).

Every OS touch is a faked seam - no process, window or taskkill runs here. The
guard under test is asymmetric by design: a kill requires chrome pids AND a
successful window enumeration showing zero of them, so these tests lean on the
failure shapes (no chrome, a windowed chrome, a failed enumeration) as much as
the zombie one.
"""

import json
from types import SimpleNamespace

from agentflow_loop import chrome_watchdog as cw


def _seams(chrome=(), windowed=(), *, kills=None, relaunch=True):
    """Canned readers. windowed=None simulates a failed EnumWindows - distinct
    from an empty set, which is a real "no windows"."""
    calls = {"kill": [], "relaunch": 0}

    def kill(pids):
        calls["kill"].append(list(pids))
        return list(kills if kills is not None else pids)

    def rel():
        calls["relaunch"] += 1
        return relaunch

    return SimpleNamespace(chrome_pids=lambda: set(chrome),
                           windowed_pids=lambda: windowed,
                           kill=kill, relaunch=rel, calls=calls)


def _settings(tmp_path):
    return SimpleNamespace(state_dir=tmp_path)


# --- detection --------------------------------------------------------------------

def test_chrome_without_a_window_is_a_zombie():
    verdict = cw.check(_seams(chrome={11, 22}, windowed={5}))
    assert verdict["zombie"] is True
    assert verdict["chrome"] == 2 and verdict["windows"] == 0
    assert verdict["pids"] == [11, 22]


def test_chrome_with_a_window_is_not_a_zombie():
    verdict = cw.check(_seams(chrome={11, 22}, windowed={22}))
    assert verdict["zombie"] is False
    assert verdict["windows"] == 1


def test_no_chrome_is_not_a_zombie():
    verdict = cw.check(_seams(chrome=set(), windowed={5}))
    assert verdict["zombie"] is False


def test_a_failed_window_enumeration_is_never_a_zombie():
    """"We could not look" must not read as "no windows" - that reading is how a
    healthy session would get killed."""
    verdict = cw.check(_seams(chrome={11}, windowed=None))
    assert verdict["zombie"] is False
    assert "error" in verdict


# --- the streak and the intervention -------------------------------------------------

def _serve(tmp_path, seams, **kw):
    return cw.serve(_settings(tmp_path), seams=seams, sleep=lambda s: None,
                    out=lambda m: None, **kw)


def test_a_zombie_is_killed_only_after_the_streak(tmp_path):
    sm = _seams(chrome={11, 22}, windowed=set())
    assert _serve(tmp_path, sm, checks=3, iterations=5) == 0
    assert sm.calls["kill"] == [[11, 22]]      # one intervention, both pids
    assert sm.calls["relaunch"] == 1


def test_a_window_appearing_resets_the_streak(tmp_path):
    windowed = iter([set(), set(), {11}, set(), set(), set()])
    sm = _seams(chrome={11})
    sm.windowed_pids = lambda: next(windowed)
    assert _serve(tmp_path, sm, checks=3, iterations=6) == 0
    assert sm.calls["kill"] == [[11]]          # only the final three sightings counted
    assert sm.calls["relaunch"] == 1


def test_a_windowed_session_is_never_killed(tmp_path):
    sm = _seams(chrome={11, 22}, windowed={11})
    assert _serve(tmp_path, sm, checks=1, iterations=5) == 0
    assert sm.calls["kill"] == [] and sm.calls["relaunch"] == 0


def test_kill_only_leaves_the_relaunch_to_the_user(tmp_path):
    sm = _seams(chrome={11}, windowed=set())
    assert _serve(tmp_path, sm, checks=1, iterations=1, relaunch=False) == 0
    assert sm.calls["kill"] == [[11]]
    assert sm.calls["relaunch"] == 0


def test_each_intervention_writes_one_audit_line(tmp_path):
    sm = _seams(chrome={11, 22}, windowed=set(), kills=[11])
    assert _serve(tmp_path, sm, checks=1, iterations=1) == 0
    log = tmp_path / cw.LOG_DIRNAME / cw.LOG_FILENAME
    rec = json.loads(log.read_text(encoding="utf-8").strip())
    assert rec["event"] == "zombie-chrome"
    assert rec["pids"] == [11, 22]
    assert rec["killed"] == [11]               # the kill report is what taskkill did
    assert rec["relaunched"] is True
    assert rec["ts"]


# --- --once and the POSIX no-op ---------------------------------------------------------

def test_once_prints_the_verdict(capsys):
    verdict = cw.once(_seams(chrome={11}, windowed=set()))
    assert verdict["zombie"] is True
    assert '"zombie": true' in capsys.readouterr().out


def test_off_windows_is_a_documented_noop(monkeypatch, capsys, tmp_path):
    """POSIX: no seams, no loop, exit 0 - the watchdog is Windows-first by the
    directive's own constraint."""
    monkeypatch.setattr(cw.os, "name", "posix")
    assert cw.default_seams() is None
    assert cw.serve(_settings(tmp_path), seams=None, iterations=1) == 0
    verdict = cw.once(None)
    assert verdict["noop"] is True
    assert "no-op" in capsys.readouterr().out


# --- automation chrome is not a zombie -------------------------------------------

def _procs(**rows):
    return {int(k[1:]): v for k, v in rows.items()}


def test_headless_and_remote_debugging_chrome_are_automation_with_children():
    from agentflow_loop import chrome_automation as ca
    procs = _procs(p1=(0, "chrome.exe --headless=new"),
                   p2=(1, "chrome.exe --type=renderer"),
                   p3=(0, "chrome.exe --remote-debugging-port=9222"),
                   p4=(3, "chrome.exe --type=gpu-process"),
                   p5=(0, "chrome.exe --no-startup-window"))
    assert ca.automation_pids(procs) == {1, 2, 3, 4}


def test_headless_chrome_is_not_flagged_but_real_windowless_zombie_still_is():
    seams = _seams(chrome={1, 2, 5}, windowed={9})
    seams.automation_pids = lambda: {1, 2}
    verdict = cw.check(seams)
    assert verdict["pids"] == [5] and verdict["zombie"] is True
    only_auto = _seams(chrome={1, 2}, windowed=set())
    only_auto.automation_pids = lambda: {1, 2}
    v2 = cw.check(only_auto)
    assert v2["zombie"] is False and v2["pids"] == []


def test_unreadable_command_lines_never_read_as_zombie():
    seams = _seams(chrome={5}, windowed=set())
    seams.automation_pids = lambda: None
    verdict = cw.check(seams)
    assert verdict["zombie"] is False and "error" in verdict
