"""recover --dry-run and the boot report (Safe_Reboot_And_Recovery, phase 0): the ordered
steps it WOULD take, none taken; the report writes only the ledger under the state dir.
All seams faked."""

import json
import subprocess
from types import SimpleNamespace

import pytest

from agentflow_loop import recover
from agentflow_loop import reboot_readiness as rr

NOW = 1_000_000_000.0


def _settings(tmp_path, **reboot):
    return SimpleNamespace(state_dir=tmp_path / "state", reboot=reboot, name="t")


def _plan_seams(**over):
    base = dict(
        uptime_s=lambda: 3 * 86400.0, boot_times=lambda: [], live_runs=lambda: [],
        pid_alive=lambda pid: True, proc_started=lambda pid: None,
        expected_end=lambda item: None, gates=lambda: [], verifies=lambda: [],
        heavy_slot=lambda: None, claims=lambda: [], unpushed_worktrees=lambda: [],
        online=lambda: True, held_orders=lambda: [], interactive_idle_min=lambda: None,
        power_mode=lambda: "normal", on_battery=lambda: False, is_laptop=lambda: False,
        update_pending=lambda: False, pool_gb=lambda: 0.5,
    )
    base.update(over)
    return SimpleNamespace(**base)


def _seams(**over):
    base = dict(
        now=lambda: NOW,
        uptime_s=lambda: 3 * 86400.0,
        supervisor_alive=lambda: False,
        lanes=lambda: [("janitor", True, False), ("verify", True, True),
                       ("runner", False, False)],            # (name, enabled, alive)
        lost_at_boot=lambda: ["devin/a.md"],
        overseers=lambda: {"claude": "stale", "devin": "live", "agy": "missing"},
        session_plan=lambda: ["checkpoint wip/session-x"],
        mail_bridge_alive=lambda: False,
        beat_cron_present=lambda: False,
        task_drift=lambda: ["schtasks /Change /TN X /ENABLE"],
        mail=lambda subject, body: None,
        plan=lambda: rr.evaluate(SimpleNamespace(reboot={}), _plan_seams(), NOW),
    )
    base.update(over)
    return SimpleNamespace(**base)


def _names(steps):
    return [s.name for s in steps]


def test_dry_run_lists_the_eight_steps_in_order(tmp_path):
    steps = recover.dry_run(_settings(tmp_path), _seams())
    assert _names(steps) == ["supervisor", "lanes", "reconcile", "overseers", "session-recover",
                             "mail-bridge", "task-drift", "doctor"]
    assert all(s.status in ("would", "skipped", "unknown") for s in steps)


def test_a_core_off_lane_is_skipped_not_started(tmp_path):
    text = recover.render(recover.dry_run(_settings(tmp_path), _seams()))
    assert "janitor" in text and "would" in text
    lanes = next(s for s in recover.dry_run(_settings(tmp_path), _seams()) if s.name == "lanes")
    assert "would start: janitor" in lanes.detail
    assert "verify (already up)" in lanes.detail
    assert "runner (disabled in [core])" in lanes.detail


def test_an_already_running_world_is_all_skipped(tmp_path):
    seams = _seams(supervisor_alive=lambda: True, lanes=lambda: [("verify", True, True)],
                   lost_at_boot=lambda: [], overseers=lambda: {"claude": "live"},
                   session_plan=lambda: [], mail_bridge_alive=lambda: True,
                   beat_cron_present=lambda: True, task_drift=lambda: [])
    steps = recover.dry_run(_settings(tmp_path), seams)
    by = {s.name: s.status for s in steps}
    assert by["supervisor"] == "skipped" and by["lanes"] == "skipped"
    assert by["reconcile"] == "skipped" and by["overseers"] == "skipped"
    assert by["task-drift"] == "skipped"


def test_a_failing_read_is_unknown_not_a_crash_and_the_rest_still_run(tmp_path):
    def boom():
        raise OSError("locked")
    steps = recover.dry_run(_settings(tmp_path), _seams(overseers=boom))
    by = {s.name: s for s in steps}
    assert by["overseers"].status == "unknown" and "locked" in by["overseers"].detail
    assert len(steps) == 8


def test_drift_is_report_only_with_the_exact_command(tmp_path):
    drift = next(s for s in recover.dry_run(_settings(tmp_path), _seams())
                 if s.name == "task-drift")
    assert "schtasks /Change /TN X /ENABLE" in drift.detail and "report only" in drift.detail


def test_dry_run_takes_no_action_and_writes_nothing(tmp_path, monkeypatch):
    st = _settings(tmp_path)
    st.state_dir.mkdir()

    def no(*a, **k):
        raise AssertionError("effect during dry-run")
    monkeypatch.setattr(subprocess, "run", no)
    monkeypatch.setattr(subprocess, "Popen", no)
    called = []
    seams = _seams(mail=lambda s, b: called.append("mail"))
    recover.dry_run(st, seams)
    assert called == [] and list(st.state_dir.iterdir()) == []


def test_recover_never_sets_power_or_registers_tasks(tmp_path, monkeypatch):
    from agentflow_loop import power
    monkeypatch.setattr(power, "set_mode", lambda *a, **k: pytest.fail("power.set_mode"))
    src = (recover.__file__)
    text = open(src, encoding="utf-8").read()
    for banned in ("set_mode", "install_task", "schtasks /Create", "Register-ScheduledTask",
                   "Restart-Computer", "shutdown", "terminate", "kill_tree"):
        assert banned not in text.replace("schtasks /Change", ""), banned
    recover.dry_run(_settings(tmp_path), _seams())


def test_boot_report_mails_once_and_writes_only_the_ledger(tmp_path):
    st = _settings(tmp_path, report=True)
    sent = []
    recover.boot_report(st, _seams(mail=lambda s, b: sent.append((s, b))), NOW)
    assert len(sent) == 1 and "reboot plan" in sent[0][1] and "supervisor" in sent[0][1]
    files = sorted(p.name for p in st.state_dir.rglob("*") if p.is_file())
    # the ledger, plus ledgers.append_path's sidecar lock (the registry's writer)
    assert set(files) <= {rr.LEDGER_FILE, rr.LEDGER_FILE + ".lock"} and rr.LEDGER_FILE in files
    rec = json.loads((st.state_dir / rr.LEDGER_FILE).read_text(encoding="utf-8"))
    assert rec["kind"] == "boot" and rec["boot_at"] == NOW - 3 * 86400.0
    assert rec["v"] == 1                       # written through the ledger registry
    assert rec["verdict"] == "READY"
    # a second report for the same boot does not append a second record, and
    # does not mail again (the ledger dedupes the boot)
    recover.boot_report(st, _seams(mail=lambda s, b: sent.append((s, b))), NOW + 60)
    assert len((st.state_dir / rr.LEDGER_FILE).read_text(encoding="utf-8").splitlines()) == 1
    assert len(sent) == 1
    # a new boot is reported and mailed
    recover.boot_report(st, _seams(mail=lambda s, b: sent.append((s, b)),
                                   uptime_s=lambda: 3600.0), NOW + 7200)
    assert len((st.state_dir / rr.LEDGER_FILE).read_text(encoding="utf-8").splitlines()) == 2
    assert len(sent) == 2


def test_boot_report_survives_a_failing_mail(tmp_path):
    st = _settings(tmp_path, report=True)

    def boom(s, b):
        raise OSError("hub down")
    recover.boot_report(st, _seams(mail=boom), NOW)
    assert (st.state_dir / rr.LEDGER_FILE).exists()


def test_report_enabled_reads_the_switch(tmp_path):
    assert recover.report_enabled(_settings(tmp_path)) is False
    assert recover.report_enabled(_settings(tmp_path, report=True)) is True
    assert recover.report_enabled(_settings(tmp_path, report="yes")) is False
    assert recover.report_enabled(SimpleNamespace()) is False
