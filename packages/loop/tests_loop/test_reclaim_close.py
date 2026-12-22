"""The reclaim close ladder - every seam is faked (snapshot tables, free_gb
readings, run_quit/close_windows/stop_pids/sleep call logs); no real process
is started, stopped or signalled and no PowerShell runs (Reclaim Memory
directive)."""

from types import SimpleNamespace

from agentflow_loop import reclaim_close as rclose


def _row(pid, ppid, name, cmdline=None, mb=100.0, created=1000.0):
    return {"pid": pid, "ppid": ppid, "name": name,
            "cmdline": name if cmdline is None else cmdline,
            "rss_mb": mb, "created": created}


def _seams(tables, frees=(10.0, 12.0), self_chain=()):
    """Fake seams: snapshot() consumes `tables` in order (the last repeats),
    free_gb() does the same with `frees`."""
    calls = {"run_quit": [], "close_windows": [], "stop_pids": [], "sleep": []}
    snaps, readings = list(tables), list(frees)

    def snapshot():
        return snaps.pop(0) if len(snaps) > 1 else snaps[0]

    def free_gb():
        return readings.pop(0) if len(readings) > 1 else readings[0]

    return SimpleNamespace(
        snapshot=snapshot, free_gb=free_gb,
        run_quit=lambda argv: calls["run_quit"].append(list(argv)),
        close_windows=lambda pids: calls["close_windows"].append(list(pids)),
        stop_pids=lambda pids: calls["stop_pids"].append(list(pids)),
        sleep=lambda s: calls["sleep"].append(s),
        self_chain=set(self_chain), calls=calls)


# --- the doors that stay shut ------------------------------------------------

def test_an_app_outside_the_catalog_is_refused(capsys):
    """No pid, no exe, no Claude - a name outside the catalog dies at the door,
    before the process table is even read."""
    seams = _seams([[]])
    assert rclose.close_app("notepad", seams=seams) == 1
    assert rclose.close_app("claude", seams=seams) == 1
    out = capsys.readouterr().out
    assert out.count("refused: not in the reclaim catalog") == 2
    assert seams.calls == {"run_quit": [], "close_windows": [],
                           "stop_pids": [], "sleep": []}


def test_a_leave_group_refuses_the_whole_close(capsys):
    """chromedriver-owned Chrome: `close chrome` sees the same leave the
    suggest report shows and no seam effect runs."""
    rows = [_row(1, 0, "python.exe", cmdline=None),
            _row(2, 1, "chromedriver.exe"),
            _row(3, 2, "chrome.exe"),
            _row(4, 3, "chrome.exe")]
    seams = _seams([rows])
    assert rclose.close_app("chrome", seams=seams, yes=True) == 1
    out = capsys.readouterr().out
    assert "refused" in out and "automation job" in out
    assert seams.calls["close_windows"] == [] and seams.calls["run_quit"] == [] \
        and seams.calls["stop_pids"] == []


def test_a_stopped_app_reports_not_running(capsys):
    seams = _seams([[_row(1, 0, "svchost.exe")]])
    assert rclose.close_app("spotify", seams=seams, yes=True) == 0
    assert "spotify is not running" in capsys.readouterr().out
    assert seams.calls["close_windows"] == []


# --- the plan -----------------------------------------------------------------

def test_the_plan_changes_nothing_without_yes(capsys):
    rows = [_row(5, 0, "spotify.exe", mb=200), _row(6, 5, "spotify.exe", mb=300)]
    for kw in ({}, {"dry_run": True}, {"yes": True, "dry_run": True}):
        seams = _seams([rows])
        assert rclose.close_app("spotify", seams=seams, **kw) == 0
        out = capsys.readouterr().out
        assert "would close the main window of 2 processes (500 MB)" in out
        assert "would wait 15s" in out and "would re-measure" in out
        assert seams.calls == {"run_quit": [], "close_windows": [],
                               "stop_pids": [], "sleep": []}, kw


def test_an_ask_group_says_may_prompt_to_save(capsys):
    rows = [_row(5, 0, "chrome.exe")]
    seams = _seams([rows])
    assert rclose.close_app("chrome", seams=seams) == 0
    assert "may prompt to save" in capsys.readouterr().out
    assert seams.calls["close_windows"] == []


# --- the real close -----------------------------------------------------------

def test_onedrive_uses_its_quit_command_not_window_close(capsys):
    rows = [_row(5, 0, "onedrive.exe",
                 cmdline='"C:\\Program Files\\Microsoft OneDrive\\OneDrive.exe"'
                         " /background")]
    seams = _seams([rows, []])
    assert rclose.close_app("onedrive", seams=seams, yes=True) == 0
    assert seams.calls["run_quit"] == [
        ["C:\\Program Files\\Microsoft OneDrive\\OneDrive.exe", "/shutdown"]]
    assert seams.calls["close_windows"] == []


def test_a_user_app_gets_window_closes_and_the_freed_report(capsys):
    rows = [_row(5, 0, "spotify.exe", mb=200), _row(6, 5, "spotify.exe", mb=300)]
    seams = _seams([rows, []], frees=(10.0, 12.0))
    assert rclose.close_app("spotify", seams=seams, yes=True) == 0
    assert seams.calls["close_windows"] == [[5, 6]]
    assert "freed 2048 MB (10.0 -> 12.0 GB)" in capsys.readouterr().out


# --- the wait and the force guard -----------------------------------------------

def test_survivors_say_so_and_stop_pids_stays_put(capsys):
    rows = [_row(5, 0, "spotify.exe")]
    seams = _seams([rows])
    assert rclose.close_app("spotify", seams=seams, yes=True, wait_s=2) == 1
    out = capsys.readouterr().out
    assert "still running, may be waiting on a prompt" in out and "[5]" in out
    assert seams.calls["stop_pids"] == [] and len(seams.calls["sleep"]) == 2


def test_force_is_ignored_when_the_catalog_says_no(capsys):
    rows = [_row(5, 0, "chrome.exe")]                     # force_ok: false
    seams = _seams([rows])
    assert rclose.close_app("chrome", seams=seams, yes=True, force=True,
                            wait_s=1) == 1
    assert "--force ignored: chrome is not marked force_ok" \
        in capsys.readouterr().out
    assert seams.calls["stop_pids"] == []


def test_force_stops_only_pids_whose_pid_and_created_still_match(capsys):
    rows = [_row(5, 0, "spotify.exe", created=100),
            _row(6, 0, "spotify.exe", created=100)]
    reuse = [_row(5, 0, "spotify.exe", created=200),     # pid recycled - skip it
             _row(6, 0, "spotify.exe", created=100)]
    gone = [_row(5, 0, "spotify.exe", created=200)]      # only the recycled one
    # snapshot calls: classify, 15 wait polls, the wait's final check, the
    # reuse guard's fresh table, the post-stop check - tables line up in order.
    tables = [rows] * 17 + [reuse] + [gone]
    seams = _seams(tables)
    assert rclose.close_app("spotify", seams=seams, yes=True, force=True,
                            wait_s=15) == 1
    assert seams.calls["stop_pids"] == [[6]]
    assert "still running" in capsys.readouterr().out


def test_force_that_clears_everything_returns_zero(capsys):
    rows = [_row(5, 0, "spotify.exe", created=100)]
    tables = [rows] * 17 + [rows] + [[]]
    seams = _seams(tables)
    assert rclose.close_app("spotify", seams=seams, yes=True, force=True,
                            wait_s=15) == 0
    assert seams.calls["stop_pids"] == [[5]]


def test_force_refuses_when_fresh_snapshot_is_now_leave(capsys):
    """Between the graceful pass and --force a chromedriver parent appears; the
    re-classify on the fresh snapshot refuses and stop_pids never runs."""
    before = [_row(1, 0, "explorer.exe"), _row(3, 1, "spotify.exe"),
              _row(4, 3, "spotify.exe")]
    after = [_row(1, 0, "explorer.exe"), _row(2, 0, "chromedriver.exe"),
             _row(3, 2, "spotify.exe"), _row(4, 3, "spotify.exe")]
    seams = _seams([before, before, after], frees=(10.0, 10.0))
    assert rclose.close_app("spotify", seams=seams, yes=True, force=True,
                            wait_s=1) == 1
    out = capsys.readouterr().out
    assert "--force refused" in out and "automation job" in out
    assert seams.calls["stop_pids"] == []


def test_force_refuses_when_a_survivor_moved_into_a_leave_group(capsys):
    """pid 3 is recycled as chromedriver.exe (new created); pid 4 keeps its
    created time and ppid 3, so it is a survivor now inside a leave group of
    another app. No stop."""
    before = [_row(1, 0, "explorer.exe"), _row(3, 1, "spotify.exe"),
              _row(4, 3, "SpotifyHelper.exe")]
    after = [_row(1, 0, "explorer.exe"),
             _row(3, 1, "chromedriver.exe", created=2000.0),
             _row(4, 3, "SpotifyHelper.exe")]
    seams = _seams([before, after], frees=(10.0, 10.0))
    assert rclose.close_app("spotify", seams=seams, yes=True, force=True,
                            wait_s=1) == 1
    out = capsys.readouterr().out
    assert "--force refused" in out
    assert seams.calls["stop_pids"] == []
