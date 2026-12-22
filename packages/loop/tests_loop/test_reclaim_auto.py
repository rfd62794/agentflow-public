"""reclaim_auto: the one-shot ladder the heavy-start gate runs before it
refuses a heavy start for free RAM - trim (always on), the opt-in Explorer
restart, then opt-in auto_ok catalog closes, under a cooldown with a
ledger and a kernel-pool diagnostic. Every probe and effect here is a fake
seam; nothing touches the real machine (the bare-attempt pytest guard is
itself covered: real effects are never reached)."""

import json
import os
from types import SimpleNamespace

import pytest

from agentflow_loop import reclaim_auto


def _settings(tmp_path, harness=None):
    return SimpleNamespace(state_dir=tmp_path, harness=harness,
                           limits=SimpleNamespace(min_free_ram_gb=1.5))


def _seams(**over):
    seams = SimpleNamespace(
        free_gb=lambda: 5.0, trim_all=lambda: (10, 3),
        restart_explorer=lambda: None, close_apps=lambda s: [],
        kernel_pool_gb=lambda: None, now=lambda: 1000.0,
        sleep=lambda s: None, log=lambda l: None)
    for key, value in over.items():
        setattr(seams, key, value)
    return seams


def test_the_trim_runs_exactly_once_per_attempt(tmp_path):
    calls = []
    seams = _seams(trim_all=lambda: calls.append(1) or (7, 2))
    result = reclaim_auto.attempt(_settings(tmp_path), 4.0, seams=seams)
    assert calls == [1]
    assert result.steps[0] == "trim: 7 trimmed, 2 skipped"
    assert result.freed_gb == result.after - result.before


def test_the_ladder_stops_as_soon_as_the_floor_is_met(tmp_path):
    hits = []
    reads = iter([2.0, 4.5])
    seams = _seams(free_gb=lambda: next(reads),
                   restart_explorer=lambda: hits.append("explorer"),
                   close_apps=lambda s: hits.append("close") or [])
    settings = _settings(tmp_path, {"reclaim_auto_restart_explorer": True})
    result = reclaim_auto.attempt(settings, 4.0, seams=seams)
    assert result.after == 4.5 and hits == []


def test_the_cooldown_blocks_then_allows(tmp_path):
    clock = {"t": 1000.0}
    calls = []
    seams = _seams(trim_all=lambda: calls.append(1) or (1, 0),
                   now=lambda: clock["t"])
    settings = _settings(tmp_path)
    reclaim_auto.attempt(settings, 4.0, seams=seams)
    second = reclaim_auto.attempt(settings, 4.0, seams=seams)
    assert calls == [1] and second.steps == []
    assert second.note == "cooldown: last attempt 0s ago"
    clock["t"] += 601
    third = reclaim_auto.attempt(settings, 4.0, seams=seams)
    assert calls == [1, 1] and third.steps


def test_a_corrupt_cooldown_file_means_no_cooldown(tmp_path):
    (tmp_path / "reclaim_auto_state.json").write_text("{oops",
                                                    encoding="utf-8")
    calls = []
    seams = _seams(trim_all=lambda: calls.append(1) or (1, 0))
    result = reclaim_auto.attempt(_settings(tmp_path), 4.0, seams=seams)
    assert calls == [1] and result.steps


def test_explorer_restart_needs_the_literal_bool_true(tmp_path):
    clock = {"t": 1000.0}
    for flag in (None, False, "false", "true", 1, "yes"):
        hits = []
        harness = {} if flag is None \
            else {"reclaim_auto_restart_explorer": flag}
        seams = _seams(free_gb=lambda: 2.0,
                       restart_explorer=lambda: hits.append(1),
                       now=lambda: clock["t"])
        reclaim_auto.attempt(_settings(tmp_path, harness), 4.0, seams=seams)
        assert hits == [], flag
        clock["t"] += 700
    hits = []
    seams = _seams(free_gb=lambda: 2.0,
                   restart_explorer=lambda: hits.append(1),
                   now=lambda: clock["t"])
    reclaim_auto.attempt(
        _settings(tmp_path, {"reclaim_auto_restart_explorer": True}),
        4.0, seams=seams)
    assert hits == [1]


def test_step_c_records_only_what_the_close_seam_closed(tmp_path):
    reads = iter([2.0, 2.0, 2.5])
    seams = _seams(free_gb=lambda: next(reads),
                   close_apps=lambda s: ["onedrive"])
    result = reclaim_auto.attempt(_settings(tmp_path), 4.0, seams=seams)
    assert result.steps[-1] == "closed onedrive"
    assert result.after == 2.5


# --- step C's own selection, in cli_commands/reclaim.py ---------------------


def _catalog(**over):
    entry = {"id": "spotify", "label": "Spotify", "exes": ["spotify.exe"],
             "kind": "user", "unsaved_risk": False, "quit_cmd": None,
             "force_ok": True, "auto_ok": True}
    entry.update(over)
    return [entry]


def _rows(name="spotify.exe", cmdline="app.exe", pid=50):
    return [{"pid": 4, "ppid": 0, "name": "services.exe",
             "cmdline": "services.exe", "rss_mb": 10.0, "created": 1.0},
            {"pid": 60, "ppid": 4, "name": "explorer.exe",
             "cmdline": "explorer.exe", "rss_mb": 10.0, "created": 1.0},
            {"pid": pid, "ppid": 60, "name": name,
             "cmdline": cmdline, "rss_mb": 300.0, "created": 1.0}]


def _pretend_windows(monkeypatch, reclaim_cli):
    """The verbs guard on os.name == "nt"; fake only the module's own view of
    it (not the global os) so the tests are platform-independent."""
    monkeypatch.setattr(reclaim_cli, "os",
                        SimpleNamespace(name="nt", getpid=os.getpid))


def _close_fakes(monkeypatch, catalog, rows):
    from agentflow_loop import reclaim_classify as rc
    from agentflow_loop import reclaim_close, reclaim_snapshot
    monkeypatch.setattr(rc, "load_catalog", lambda: catalog)
    monkeypatch.setattr(reclaim_snapshot, "snapshot", lambda: rows)
    calls = []
    monkeypatch.setattr(reclaim_close, "close_app",
                        lambda app_id, **kw: calls.append((app_id, kw)) or 0)
    return calls


def test_an_auto_ok_false_app_is_never_closed(tmp_path, monkeypatch):
    from agentflow_loop.cli_commands import reclaim as reclaim_cli
    calls = _close_fakes(monkeypatch, _catalog(auto_ok=False), _rows())
    assert reclaim_cli.auto_close_apps(_settings(tmp_path)) == []
    assert calls == []


def test_an_auto_ok_app_with_an_ask_group_is_never_closed(tmp_path, monkeypatch):
    from agentflow_loop.cli_commands import reclaim as reclaim_cli
    calls = _close_fakes(monkeypatch,
                         _catalog(id="chrome", exes=["chrome.exe"],
                                  unsaved_risk=True),
                         _rows(name="chrome.exe"))
    assert reclaim_cli.auto_close_apps(_settings(tmp_path)) == []
    assert calls == []


def test_an_auto_ok_app_with_a_leave_group_is_never_closed(tmp_path, monkeypatch):
    from agentflow_loop.cli_commands import reclaim as reclaim_cli
    calls = _close_fakes(monkeypatch, _catalog(), _rows(cmdline=None))
    assert reclaim_cli.auto_close_apps(_settings(tmp_path)) == []
    assert calls == []


def test_an_auto_ok_closeable_app_gets_the_graceful_close(tmp_path, monkeypatch):
    from agentflow_loop.cli_commands import reclaim as reclaim_cli
    _pretend_windows(monkeypatch, reclaim_cli)
    calls = _close_fakes(monkeypatch, _catalog(), _rows())
    assert reclaim_cli.auto_close_apps(_settings(tmp_path)) == ["spotify"]
    assert len(calls) == 1
    app_id, kw = calls[0]
    assert app_id == "spotify" and kw["yes"] is True and kw["force"] is False


# --- the kernel-pool diagnostic ----------------------------------------------


def test_the_kernel_pool_warning_fires_above_the_threshold(tmp_path):
    logged = []
    seams = _seams(kernel_pool_gb=lambda: 7.3, log=logged.append)
    result = reclaim_auto.attempt(_settings(tmp_path), 4.0, seams=seams)
    assert result.note == "kernel pool 7.3 GB - only a reboot reclaims it"
    assert logged == [
        "heavy-gate:kernel-pool: kernel pool 7.3 GB - "
        "only a reboot reclaims it"]


def test_the_kernel_pool_note_is_quiet_at_below_and_none(tmp_path):
    clock = {"t": 1000.0}
    for pool in (3.0, 1.0, None):
        logged = []
        seams = _seams(kernel_pool_gb=lambda: pool, log=logged.append,
                       now=lambda: clock["t"])
        result = reclaim_auto.attempt(_settings(tmp_path), 4.0, seams=seams)
        assert result.note == "" and logged == [], pool
        clock["t"] += 700


# --- cooldown skip / dry run / ledger -----------------------------------------


def test_the_ledger_records_one_line_per_real_attempt(tmp_path):
    clock = {"t": 1000.0}
    settings = _settings(tmp_path)
    seams = _seams(trim_all=lambda: (7, 2), kernel_pool_gb=lambda: 1.0,
                   now=lambda: clock["t"])
    reclaim_auto.attempt(settings, 4.0, seams=seams)
    reclaim_auto.attempt(settings, 4.0, seams=seams)              # cooldown
    reclaim_auto.attempt(settings, 4.0, seams=seams, dry_run=True)
    lines = (tmp_path / "reclaim_auto.jsonl").read_text(
        encoding="utf-8").splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["need_gb"] == 4.0 and rec["trimmed"] == 7 \
        and rec["skipped"] == 2
    assert rec["steps"] and rec["kernel_pool_gb"] == 1.0
    assert "before" in rec and "after" in rec and "at" in rec


def test_a_dry_run_calls_no_effect_seam_and_writes_nothing(tmp_path):
    calls = []
    seams = _seams(free_gb=lambda: 2.0,
                   trim_all=lambda: calls.append("trim") or (0, 0),
                   restart_explorer=lambda: calls.append("explorer"),
                   close_apps=lambda s: calls.append("close") or [])
    settings = _settings(tmp_path, {"reclaim_auto_restart_explorer": True})
    result = reclaim_auto.attempt(settings, 4.0, seams=seams, dry_run=True)
    assert calls == [] and "would trim" in result.steps
    assert "would restart explorer" in result.steps
    assert not (tmp_path / "reclaim_auto_state.json").exists()
    assert not (tmp_path / "reclaim_auto.jsonl").exists()
    assert not (tmp_path / "gate-log.json").exists()


def test_a_dry_run_names_the_auto_ok_apps_it_would_close(tmp_path, monkeypatch):
    from agentflow_loop import reclaim_classify as rc
    monkeypatch.setattr(rc, "load_catalog", lambda: [
        {"id": "onedrive", "auto_ok": True},
        {"id": "chrome", "auto_ok": False}])
    result = reclaim_auto.attempt(_settings(tmp_path), 4.0,
                                  seams=_seams(free_gb=lambda: 2.0),
                                  dry_run=True)
    assert "would close onedrive" in result.steps
    assert not any("chrome" in s for s in result.steps)


def test_the_shipped_catalog_marks_every_app_auto_ok_false():
    from agentflow_loop import reclaim_classify as rc
    for app in rc.load_catalog():
        assert app.get("auto_ok") is False, app["id"]


# --- the `agentflow reclaim auto` verb ----------------------------------------


def test_the_auto_verb_reports_and_exits_on_the_result(
        tmp_path, monkeypatch, capsys):
    from agentflow_loop import cli
    from agentflow_loop.cli_commands import reclaim as reclaim_cli
    _pretend_windows(monkeypatch, reclaim_cli)
    monkeypatch.setattr(reclaim_cli, "load_settings",
                        lambda: _settings(tmp_path))
    monkeypatch.setattr(reclaim_auto, "default_seams",
                        lambda: _seams(free_gb=lambda: 2.0))
    assert cli.main(["reclaim", "auto", "--need-gb", "4.0"]) == 1
    out = capsys.readouterr().out
    assert "before: 2.0 GB" in out and "after: 2.0 GB" in out
    assert "trim: 10 trimmed, 3 skipped" in out


def test_the_auto_verb_dry_run_always_exits_zero(
        tmp_path, monkeypatch, capsys):
    from agentflow_loop import cli
    from agentflow_loop.cli_commands import reclaim as reclaim_cli
    _pretend_windows(monkeypatch, reclaim_cli)
    monkeypatch.setattr(reclaim_cli, "load_settings",
                        lambda: _settings(tmp_path))
    monkeypatch.setattr(reclaim_auto, "default_seams",
                        lambda: _seams(free_gb=lambda: 2.0))
    assert cli.main(["reclaim", "auto", "--need-gb", "4.0",
                     "--dry-run"]) == 0
    assert "would trim" in capsys.readouterr().out


# --- the low-memory watch ------------------------------------------------------


@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr(reclaim_auto, "_is_windows", lambda: True)


def test_watch_below_threshold_trims_once_and_writes_the_ledger(tmp_path, windows):
    calls = []
    readings = iter([1.2, 2.7])
    seams = _seams(free_gb=lambda: next(readings),
                   trim_all=lambda: calls.append("trim") or (6, 2),
                   kernel_pool_gb=lambda: 1.0)
    result = reclaim_auto.watch(_settings(tmp_path), seams=seams)
    assert calls == ["trim"]
    assert result.before == 1.2 and result.after == 2.7
    assert result.steps == ["trim: 6 trimmed, 2 skipped"]
    lines = (tmp_path / "reclaim_auto.jsonl").read_text(
        encoding="utf-8").splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert set(rec) == {"at", "need_gb", "before", "after", "steps", "trimmed",
                        "skipped", "kernel_pool_gb", "trigger"}
    assert rec["need_gb"] == 2.0 and rec["before"] == 1.2
    assert rec["after"] == 2.7 and rec["trigger"] == "low-ram-watch"
    state = json.loads((tmp_path / "reclaim_auto_state.json").read_text(
        encoding="utf-8"))
    assert state == {"last_watch": 1000.0}


@pytest.mark.parametrize("free", [2.0, 2.5])
def test_watch_at_or_above_threshold_does_nothing(tmp_path, windows, free):
    calls = []
    seams = _seams(free_gb=lambda: free,
                   trim_all=lambda: calls.append("trim") or (1, 0))
    assert reclaim_auto.watch(_settings(tmp_path), seams=seams) is None
    assert calls == []
    assert not (tmp_path / "reclaim_auto_state.json").exists()
    assert not (tmp_path / "reclaim_auto.jsonl").exists()


def test_watch_a_failed_or_false_probe_never_trims(tmp_path, windows):
    calls = []

    def boom():
        raise OSError("probe lost")

    for probe in (boom, lambda: None, lambda: 0.0, lambda: float("nan")):
        seams = _seams(free_gb=probe,
                       trim_all=lambda: calls.append("trim") or (1, 0))
        assert reclaim_auto.watch(_settings(tmp_path), seams=seams) is None
    assert calls == []
    assert not (tmp_path / "reclaim_auto_state.json").exists()
    assert not (tmp_path / "reclaim_auto.jsonl").exists()


def test_watch_cooldown_blocks_then_allows(tmp_path, windows):
    clock = {"t": 1000.0}
    calls = []
    seams = _seams(free_gb=lambda: 1.0,
                   trim_all=lambda: calls.append("trim") or (1, 0),
                   now=lambda: clock["t"])
    settings = _settings(tmp_path)
    assert reclaim_auto.watch(settings, seams=seams) is not None
    assert reclaim_auto.watch(settings, seams=seams) is None
    assert calls == ["trim"]
    clock["t"] += 601
    assert reclaim_auto.watch(settings, seams=seams) is not None
    assert calls == ["trim", "trim"]


def test_watch_a_recent_last_attempt_holds_the_watch(tmp_path, windows):
    (tmp_path / "reclaim_auto_state.json").write_text(
        json.dumps({"last_attempt": 900.0}), encoding="utf-8")
    calls = []
    seams = _seams(free_gb=lambda: 1.0,
                   trim_all=lambda: calls.append("trim") or (1, 0),
                   now=lambda: 1000.0)
    assert reclaim_auto.watch(_settings(tmp_path), seams=seams) is None
    assert calls == []


def test_watch_stamp_does_not_put_attempt_into_cooldown(tmp_path, windows):
    calls = []
    seams = _seams(free_gb=lambda: 1.0,
                   trim_all=lambda: calls.append("trim") or (1, 0))
    settings = _settings(tmp_path)
    assert reclaim_auto.watch(settings, seams=seams) is not None
    assert reclaim_auto.attempt(settings, 4.0, seams=seams).steps
    assert calls == ["trim", "trim"]
    state = json.loads((tmp_path / "reclaim_auto_state.json").read_text(
        encoding="utf-8"))
    assert state == {"last_watch": 1000.0, "last_attempt": 1000.0}


def test_watch_never_restarts_explorer_or_closes_apps(tmp_path, windows):
    def explode():
        raise AssertionError("a destructive seam was called")

    readings = iter([1.0, 2.5])
    seams = _seams(free_gb=lambda: next(readings),
                   restart_explorer=explode,
                   close_apps=lambda s: explode())
    settings = _settings(tmp_path, {"reclaim_auto_restart_explorer": True})
    result = reclaim_auto.watch(settings, seams=seams)
    assert result is not None and result.after == 2.5


def test_watch_zero_threshold_turns_it_off(tmp_path, windows):
    calls = []
    seams = _seams(free_gb=lambda: 1.0,
                   trim_all=lambda: calls.append("trim") or (1, 0))
    settings = _settings(tmp_path, {"low_ram_watch_gb": 0})
    assert reclaim_auto.watch(settings, seams=seams) is None
    assert calls == []


def test_watch_does_nothing_off_windows(tmp_path, monkeypatch):
    monkeypatch.setattr(reclaim_auto, "_is_windows", lambda: False)
    calls = []
    seams = _seams(free_gb=lambda: 1.0,
                   trim_all=lambda: calls.append("trim") or (1, 0))
    assert reclaim_auto.watch(_settings(tmp_path), seams=seams) is None
    assert calls == []


def test_a_bare_watch_in_a_test_run_does_nothing(tmp_path, monkeypatch):
    def real_seams():
        raise AssertionError("the real seams were reached")

    monkeypatch.setattr(reclaim_auto, "default_seams", real_seams)
    assert reclaim_auto.watch(_settings(tmp_path)) is None


def test_watch_unwritable_state_does_not_trim(tmp_path, windows):
    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory", encoding="utf-8")
    for state_dir in (None, blocked):
        calls = []
        settings = _settings(tmp_path)
        settings.state_dir = state_dir
        seams = _seams(free_gb=lambda: 1.0,
                       trim_all=lambda: calls.append("trim") or (1, 0))
        assert reclaim_auto.watch(settings, seams=seams) is None
        assert calls == []
