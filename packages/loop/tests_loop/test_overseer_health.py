"""WP4 doctor rows (Overseer_Survives_Session_Death): resident driver + its
devin acp session, the claude heartbeat dead-man's switch, the Devin pane
task's last result, and the machine-sample task's profile gate."""

import json
import os
from datetime import datetime, timedelta
from types import SimpleNamespace

from agentflow_loop import doctor, overseer_driver

NOW = datetime(2026, 11, 23, 15, 0, 0).astimezone()


def _st(tmp_path, name="tower-b"):
    sd = tmp_path / "state"
    sd.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(state_dir=sd, name=name)


def _driver_state(st, **kw):
    overseer_driver.state_path(st).write_text(json.dumps(kw), encoding="utf-8")


def _lock(st, pid=4242):
    overseer_driver.lock_path(st).write_text(
        json.dumps({"pid": pid, "started": 1.0}), encoding="utf-8")


def _bad(rows):
    return [m for ok, m in rows if not ok]


def _severity(message):
    return doctor.severity(False, message)


# --- the resident driver / acp session -----------------------------------------


def test_no_driver_no_state_is_informational(tmp_path):
    rows = doctor.overseer_health_checks(_st(tmp_path), task_info=lambda n: None,
                                         now=NOW)
    assert not _bad(rows)
    assert any("not running" in m for _, m in rows)


def test_acp_session_up_is_green(tmp_path):
    st = _st(tmp_path)
    _driver_state(st, acp_pid=777)
    rows = doctor.overseer_health_checks(st, task_info=lambda n: None, now=NOW)
    assert not _bad(rows)
    assert any("acp session up (pid 777)" in m for _, m in rows)


def test_acp_down_under_the_stale_line_is_a_retry(tmp_path):
    st = _st(tmp_path)
    _lock(st)
    _driver_state(st, acp_pid=None,
                  open_fail_since=(NOW - timedelta(minutes=5)).isoformat())
    rows = doctor.overseer_health_checks(st, task_info=lambda n: None,
                                         pid_check=lambda *a: True, now=NOW)
    assert not _bad(rows)
    assert any("down 5m" in m and "retrying" in m for _, m in rows)


def test_acp_down_past_15_minutes_is_a_warn(tmp_path):
    st = _st(tmp_path)
    _lock(st)
    _driver_state(st, acp_pid=None,
                  open_fail_since=(NOW - timedelta(minutes=22)).isoformat())
    rows = doctor.overseer_health_checks(st, task_info=lambda n: None,
                                         pid_check=lambda *a: True, now=NOW)
    bad = _bad(rows)
    assert len(bad) == 1
    assert "acp session down 22m" in bad[0]
    assert "overseer-driver.log" in bad[0]
    assert _severity(bad[0]) == "warn"


def test_acp_last_good_anchors_the_streak_when_fail_since_is_absent(tmp_path):
    st = _st(tmp_path)
    _lock(st)
    _driver_state(st, acp_pid=None,
                  acp_last_good=(NOW - timedelta(minutes=40)).isoformat())
    rows = doctor.overseer_health_checks(st, task_info=lambda n: None,
                                         pid_check=lambda *a: True, now=NOW)
    bad = _bad(rows)
    assert len(bad) == 1 and "down 40m" in bad[0]


def test_a_dead_driver_lock_reads_as_not_running(tmp_path):
    st = _st(tmp_path)
    _lock(st)
    _driver_state(st, acp_pid=None,
                  open_fail_since=(NOW - timedelta(minutes=90)).isoformat())
    rows = doctor.overseer_health_checks(st, task_info=lambda n: None,
                                         pid_check=lambda *a: False, now=NOW)
    assert not _bad(rows)
    assert any("not running" in m for _, m in rows)


# --- the claude heartbeat -------------------------------------------------------


def test_no_heartbeat_file_is_informational(tmp_path):
    rows = doctor.overseer_health_checks(_st(tmp_path), task_info=lambda n: None,
                                         now=NOW)
    assert not _bad(rows)
    assert any("claude heartbeat: none yet" in m for _, m in rows)


def test_a_fresh_heartbeat_is_green(tmp_path):
    st = _st(tmp_path)
    (st.state_dir / "tower-claude.heartbeat").write_text(
        (NOW - timedelta(seconds=40)).isoformat(), encoding="utf-8")
    rows = doctor.overseer_health_checks(st, task_info=lambda n: None, now=NOW)
    assert not _bad(rows)
    assert any("claude heartbeat:" in m and "ago" in m for _, m in rows)


def test_a_stale_heartbeat_warns_with_the_relaunch_hint(tmp_path):
    st = _st(tmp_path)
    (st.state_dir / "tower-claude.heartbeat").write_text(
        (NOW - timedelta(minutes=31)).isoformat(), encoding="utf-8")
    rows = doctor.overseer_health_checks(st, task_info=lambda n: None, now=NOW)
    bad = _bad(rows)
    assert len(bad) == 1
    assert "stale 31m" in bad[0] and "overseer_terminal.ps1" in bad[0]
    assert _severity(bad[0]) == "warn"


def test_an_unparseable_heartbeat_falls_back_to_mtime(tmp_path):
    st = _st(tmp_path)
    path = st.state_dir / "tower-claude.heartbeat"
    path.write_text("not a timestamp", encoding="utf-8")
    old = (NOW - timedelta(minutes=20)).timestamp()
    os.utime(path, (old, old))
    rows = doctor.overseer_health_checks(st, task_info=lambda n: None, now=NOW)
    bad = _bad(rows)
    assert len(bad) == 1 and "stale" in bad[0]


def test_the_heartbeat_name_follows_the_install_suffix(tmp_path):
    st = _st(tmp_path, name="personal-laptop")
    (st.state_dir / "laptop-claude.heartbeat").write_text(
        (NOW - timedelta(seconds=30)).isoformat(), encoding="utf-8")
    rows = doctor.overseer_health_checks(st, task_info=lambda n: None, now=NOW)
    assert not _bad(rows)
    assert any("claude heartbeat:" in m for _, m in rows)


# --- the Devin pane task --------------------------------------------------------


def test_an_unregistered_pane_task_is_informational(tmp_path):
    rows = doctor.overseer_health_checks(_st(tmp_path), task_info=lambda n: None,
                                         now=NOW)
    assert not _bad(rows)
    assert any("install-task devin-overseer" in m for _, m in rows)


def test_a_nonzero_pane_task_result_is_a_warn(tmp_path):
    info = {"status": "Ready", "last_result": "0x1"}
    rows = doctor.overseer_health_checks(_st(tmp_path),
                                         task_info=lambda n: dict(info), now=NOW)
    bad = _bad(rows)
    assert len(bad) == 1
    assert "last result 0x1" in bad[0]
    assert _severity(bad[0]) == "warn"


def test_a_clean_pane_task_result_is_green(tmp_path):
    info = {"status": "Running", "last_result": "0"}
    rows = doctor.overseer_health_checks(_st(tmp_path),
                                         task_info=lambda n: dict(info), now=NOW)
    assert not _bad(rows)
    assert any('"AgentFlow Devin Overseer" running' in m for _, m in rows)


# --- the machine-sample task row (WP5) -------------------------------------------


def _tasks_csv(*rows):
    header = '"HostName","TaskName","Next Run Time","Status"'
    return "\n".join([header] + [f'"H","\\{n}","t","{st}"' for n, st in rows])


def _task_rows(settings, *tasks):
    return doctor._task_checks(settings, task_lister=lambda: _tasks_csv(*tasks),
                               priority_lister=lambda: "")


def test_machine_sample_task_unexpected_without_profile(tmp_path):
    st = _st(tmp_path)
    rows = _task_rows(st, ("AgentFlow Collective", "Ready"))
    assert not any("Machine Sample" in m for _, m in rows)


def test_machine_sample_task_missing_is_informational_when_profiled(tmp_path):
    st = _st(tmp_path)
    st.profile = {"enabled": True}
    rows = _task_rows(st, ("AgentFlow Collective", "Ready"))
    assert not _bad(rows)
    assert any('scheduled task "AgentFlow Machine Sample": not registered - '
               'run `agentflow install-task machine-sample`' == m for _, m in rows)


def test_machine_sample_task_ready_is_green_and_disabled_warns(tmp_path):
    st = _st(tmp_path)
    st.profile = {"enabled": True}
    rows = _task_rows(st, ("AgentFlow Collective", "Ready"),
                      ("AgentFlow Machine Sample", "Ready"))
    assert any('"AgentFlow Machine Sample": ready' in m for _, m in rows)
    rows = _task_rows(st, ("AgentFlow Collective", "Ready"),
                      ("AgentFlow Machine Sample", "Disabled"))
    assert (False, 'scheduled task "AgentFlow Machine Sample": disabled') in rows
