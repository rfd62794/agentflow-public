"""Fault-injection tests for the six core invariants (Core_Invariants_Watchdog
Directive WP5): one fault per check, the alert machine's exactly-once, grace
and auto-clear, and the restart pass's pid+start-time/progress guards - a
live-but-quiet lane is never killed."""

from __future__ import annotations

import dataclasses
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import core_invariants as ci
from agentflow_loop import core_invariants_watchdog as wd
from agentflow_loop import ledgers

NOW = 1_800_000_000.0


def _settings(tmp_path, core=None):
    return SimpleNamespace(state_dir=tmp_path, core=core or {}, name="test-install",
                           source=None)


def _fake_venv(tmp_path) -> Path:
    scripts = tmp_path / ".venv" / ("Scripts" if os.name == "nt" else "bin")
    scripts.mkdir(parents=True, exist_ok=True)
    (scripts / ("python.exe" if os.name == "nt" else "python")).write_text("x")
    (scripts / ("agentflow.exe" if os.name == "nt" else "agentflow")).write_text("x")
    return tmp_path / ".venv"


def _seams(tmp_path, **over):
    """Benign defaults: every check passes unless a test injects a fault."""
    lanes = tmp_path / "lanes"
    lanes.mkdir(exist_ok=True)
    _fake_venv(tmp_path)
    base = dict(
        now=lambda: NOW,
        repo=tmp_path,
        git=lambda repo, *a: (0, "main\n"),
        home_branch=lambda repo: "main",
        queue_dirty=lambda repo: [],
        read_text=ci._read_text,
        read_json=lambda p: _json(p),
        read_events=lambda p: _events(p),
        heartbeat_files=lambda sd: sorted(Path(sd, "lanes").glob("*.heartbeat.json")),
        pid_alive=lambda pid, started=None: True,
        kill_tree=lambda pid: True,
        run=lambda argv: (0, ""),
        exe_locked=lambda p: False,
        mail=lambda settings: [],
        hub_health=lambda: None,
    )
    base.update(over)
    return SimpleNamespace(**base)


def _json(path) -> dict | None:
    try:
        rec = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return rec if isinstance(rec, dict) else None


def _events(path) -> list:
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    return [json.loads(line) for line in lines if line.strip()]


def _iso(ago_s: float) -> str:
    return datetime.fromtimestamp(NOW - ago_s, tz=timezone.utc).isoformat()


def _find(findings, key):
    return next(f for f in findings if f.key == key)


# --- (a) live queue checkout ---------------------------------------------------


def test_checkout_off_home_branch_and_stranded_writes(tmp_path):
    seams = _seams(tmp_path,
                   git=lambda repo, *a: (0, "wd-beat-update\n"),
                   queue_dirty=lambda repo: [("docs/directives/Foo.md", NOW - 7200),
                                             ("docs/directives/Bar.md", NOW - 30)])
    findings = ci.run_all(_settings(tmp_path), seams)
    f = _find(findings, "checkout")
    assert not f.ok
    assert "wd-beat-update" in f.text
    assert "Foo.md" in f.text and "Bar.md" not in f.text   # only the >60min file is stranded
    assert f.fix


def test_checkout_clean(tmp_path):
    findings = ci.run_all(_settings(tmp_path), _seams(tmp_path))
    assert _find(findings, "checkout").ok


def test_failed_checkout_reads_are_unknown_not_healthy(tmp_path):
    seams = _seams(tmp_path, git=lambda repo, *a: (1, "fatal: not a git repository"))
    f = _find(ci.run_all(_settings(tmp_path), seams), "checkout")
    assert f.state == "unknown" and not f.ok

    seams = _seams(tmp_path, queue_dirty=lambda repo: None)
    f = _find(ci.run_all(_settings(tmp_path), seams), "checkout")
    assert f.state == "unknown" and "git status" in f.text


# --- (b) accounts-ok stamp -----------------------------------------------------


def test_accounts_stamp_stale(tmp_path):
    (tmp_path / "accounts-ok").write_text(
        datetime.fromtimestamp(NOW - 7200).isoformat(), encoding="utf-8")
    seams = _seams(tmp_path)
    findings = ci.run_all(_settings(tmp_path), seams)
    f = _find(findings, "accounts")
    assert not f.ok and "7200" in f.text and f.fix


def test_accounts_stamp_missing_and_fresh(tmp_path):
    # No stamp reads like an absent lane: "not run yet", never a failure.
    findings = ci.run_all(_settings(tmp_path), _seams(tmp_path))
    assert _find(findings, "accounts").ok
    (tmp_path / "accounts-ok").write_text(
        datetime.fromtimestamp(NOW - 60).isoformat(), encoding="utf-8")
    findings = ci.run_all(_settings(tmp_path), _seams(tmp_path))
    assert _find(findings, "accounts").ok


def test_garbled_accounts_stamp_is_unknown_not_healthy(tmp_path):
    (tmp_path / "accounts-ok").write_text("not-a-timestamp", encoding="utf-8")
    f = _find(ci.run_all(_settings(tmp_path), _seams(tmp_path)), "accounts")
    assert f.state == "unknown" and not f.ok and f.unknown
    assert "not a readable timestamp" in f.text


# --- (c) lane/supervisor heartbeats --------------------------------------------


def test_absent_lanes_are_not_a_failure(tmp_path):
    findings = ci.run_all(_settings(tmp_path), _seams(tmp_path))
    assert _find(findings, "lanes").ok
    assert _find(findings, "supervisor").ok              # never started: informational


def test_stale_lane_heartbeat_is_a_restart_candidate(tmp_path):
    lanes = tmp_path / "lanes"
    lanes.mkdir()
    (lanes / "build.heartbeat.json").write_text(json.dumps(
        {"pid": 4242, "started": 111.0, "at": _iso(900)}), encoding="utf-8")
    findings = ci.run_all(_settings(tmp_path), _seams(tmp_path))
    f = _find(findings, "lane:build")
    assert not f.ok and f.restart and f.restart["pid"] == 4242


def test_heartbeat_without_started_is_alert_only(tmp_path):
    lanes = tmp_path / "lanes"
    lanes.mkdir()
    (lanes / "build.heartbeat.json").write_text(json.dumps(
        {"pid": 4242, "at": _iso(900)}), encoding="utf-8")   # no started: unprovable
    findings = ci.run_all(_settings(tmp_path), _seams(tmp_path))
    f = _find(findings, "lane:build")
    assert not f.ok and f.restart is None


def test_supervisor_stale_heartbeat(tmp_path):
    (tmp_path / "shell.pid").write_text(
        json.dumps({"pid": 99, "started": 50.0}), encoding="utf-8")
    (tmp_path / "shell-heartbeat.json").write_text(
        json.dumps({"pid": 99, "at": _iso(900)}), encoding="utf-8")
    findings = ci.run_all(_settings(tmp_path), _seams(tmp_path))
    f = _find(findings, "supervisor")
    assert not f.ok and f.restart and f.restart["kind"] == "supervisor"


# --- (d) venv ------------------------------------------------------------------


def test_venv_import_fails(tmp_path):
    venv = _fake_venv(tmp_path)
    f = ci.check_venv(venv, run=lambda argv: (1, "ModuleNotFoundError"),
                      exe_locked=lambda p: False)
    assert not f.ok and "uv sync" in f.fix


def test_venv_exe_locked_mid_sync(tmp_path):
    f = ci.check_venv(_fake_venv(tmp_path), run=lambda argv: (0, ""),
                      exe_locked=lambda p: True)
    assert not f.ok and "locked" in f.text


def test_venv_exe_lock_probe_failure_is_unknown_not_healthy(tmp_path):
    f = ci.check_venv(_fake_venv(tmp_path), run=lambda argv: (0, ""),
                      exe_locked=lambda p: None)
    assert f.state == "unknown" and not f.ok
    assert "cannot tell" in f.text


def test_venv_ok(tmp_path):
    f = ci.check_venv(_fake_venv(tmp_path), run=lambda argv: (0, ""),
                      exe_locked=lambda p: False)
    assert f.ok


# --- (e) overseer session-open streak -------------------------------------------


def test_session_open_streak_over_threshold(tmp_path):
    (tmp_path / "overseer-driver.json").write_text(json.dumps(
        {"open_fail_streak": 12, "open_fail_since": "2026-11-23T10:00:00"}),
        encoding="utf-8")
    (tmp_path / "overseer_events.jsonl").write_text(
        json.dumps({"kind": "alert", "level": "alert",
                    "text": "devin acp could not open a session - EPIPE"}) + "\n",
        encoding="utf-8")
    findings = ci.run_all(_settings(tmp_path), _seams(tmp_path))
    f = _find(findings, "session")
    assert not f.ok and "12" in f.text and "EPIPE" in f.text and f.fix


def test_session_open_streak_under_threshold(tmp_path):
    (tmp_path / "overseer-driver.json").write_text(
        json.dumps({"open_fail_streak": 3}), encoding="utf-8")
    findings = ci.run_all(_settings(tmp_path), _seams(tmp_path))
    assert _find(findings, "session").ok


def test_garbled_overseer_driver_state_is_unknown_not_healthy(tmp_path):
    (tmp_path / "overseer-driver.json").write_text("{garbled", encoding="utf-8")
    f = _find(ci.run_all(_settings(tmp_path), _seams(tmp_path)), "session")
    assert f.state == "unknown" and not f.ok
    assert "exists but is unreadable" in f.text


# --- (f) mail ------------------------------------------------------------------


def _mail_msgs(n, ago_s):
    return [{"verified": False, "at": _iso(ago_s)} for _ in range(n)]


def test_mail_signature_failures_over_threshold(tmp_path):
    seams = _seams(tmp_path, mail=lambda s: _mail_msgs(6, 100),
                   hub_health=lambda: (True, "answers", {}))
    findings = ci.run_all(_settings(tmp_path), seams)
    f = _find(findings, "mail")
    assert not f.ok and "6 signature" in f.text


def test_mail_hub_unreachable_and_skew(tmp_path):
    bad = _seams(tmp_path, mail=lambda s: [],
                 hub_health=lambda: (False, "unreachable (timeout)", {}))
    findings = ci.run_all(_settings(tmp_path), bad)
    assert not _find(findings, "mail").ok

    skewed = _seams(tmp_path, mail=lambda s: [],
                    hub_health=lambda: (True, "answers",
                                        {"last_request_at": NOW - 4000, "idle_s": 0}))
    findings = ci.run_all(_settings(tmp_path), skewed)
    f = _find(findings, "mail")
    assert not f.ok and "skew" in f.text


def test_mail_healthy(tmp_path):
    seams = _seams(tmp_path, mail=lambda s: _mail_msgs(2, 100),
                   hub_health=lambda: (True, "answers",
                                       {"last_request_at": NOW - 5, "idle_s": 5}))
    assert _find(ci.run_all(_settings(tmp_path), seams), "mail").ok


# --- the alert machine ----------------------------------------------------------


def _failing_stamp_seams(tmp_path):
    """The injected fault the alert tests run: a stale accounts-ok stamp."""
    (tmp_path / "accounts-ok").write_text(
        datetime.fromtimestamp(NOW - 7200).isoformat(), encoding="utf-8")
    return _seams(tmp_path)


def _sent():
    out = []

    def notify(text, urgent=False, message=None):
        out.append((text, urgent))
        return "sent"
    return notify, out


def test_alert_exactly_once_per_condition(tmp_path):
    core = {"alert_grace_passes": 1, "escalate_every_passes": 99}
    settings = _settings(tmp_path, core)
    seams = _failing_stamp_seams(tmp_path)
    notify, sent = _sent()
    wd.run_once(settings, seams, notify)
    wd.run_once(settings, seams, notify)
    wd.run_once(settings, seams, notify)
    alerts = [t for t, u in sent if "accounts" in t]
    assert len(alerts) == 1


def test_grace_period_suppresses_first_pass(tmp_path):
    core = {"alert_grace_passes": 2}
    settings = _settings(tmp_path, core)
    seams = _failing_stamp_seams(tmp_path)
    notify, sent = _sent()
    wd.run_once(settings, seams, notify)
    assert not sent                                   # one quiet pass never pages
    wd.run_once(settings, seams, notify)
    assert any("accounts" in t for t, _ in sent)


def test_unknown_state_alerts_like_a_failed_invariant(tmp_path):
    (tmp_path / "accounts-ok").write_text("garbled", encoding="utf-8")
    notify, sent = _sent()
    findings = wd.run_once(_settings(tmp_path, {"alert_grace_passes": 1}),
                           _seams(tmp_path), notify)
    assert _find(findings, "accounts").unknown
    assert any("accounts" in t and "readable timestamp" in t for t, _ in sent)
    records, _bad = ledgers.read(tmp_path, "watchdog-findings")
    assert any(r.get("condition") == "accounts" and r.get("state") == "unknown"
               for r in records)


def test_streak_escalation(tmp_path):
    core = {"alert_grace_passes": 1, "escalate_every_passes": 2}
    settings = _settings(tmp_path, core)
    seams = _failing_stamp_seams(tmp_path)
    notify, sent = _sent()
    for _ in range(3):
        wd.run_once(settings, seams, notify)
    assert any(urgent for _, urgent in sent)


def test_auto_clear(tmp_path):
    core = {"alert_grace_passes": 1, "escalate_every_passes": 99}
    settings = _settings(tmp_path, core)
    notify, sent = _sent()
    wd.run_once(settings, _failing_stamp_seams(tmp_path), notify)
    # The condition resolves: the stamp appears fresh.
    (tmp_path / "accounts-ok").write_text(
        datetime.fromtimestamp(NOW).isoformat(), encoding="utf-8")
    wd.run_once(settings, _seams(tmp_path), notify)
    assert any("accounts cleared" in t for t, _ in sent)
    assert "accounts" not in _json(tmp_path / "watchdog-state.json")["conditions"]
    # And a later healthy pass does not re-clear.
    wd.run_once(settings, _seams(tmp_path), notify)
    assert len([t for t, _ in sent if "accounts cleared" in t]) == 1


def test_every_finding_lands_in_the_ledger(tmp_path):
    core = {"alert_grace_passes": 1}
    wd.run_once(_settings(tmp_path, core), _failing_stamp_seams(tmp_path))
    records, _bad = ledgers.read(tmp_path, "watchdog-findings")
    assert any(r.get("condition") == "accounts" for r in records)


def test_watchdog_findings_ledger_has_retention_and_a_byte_cap(tmp_path, monkeypatch):
    """The once-unbounded findings ledger rotates through the registry's janitor
    policy: 7 days of incident history, with a byte cap under doctor's 50 MB warn."""
    entry = ledgers.ledger("watchdog-findings")
    assert entry.retention_days == 7
    assert 0 < entry.max_bytes < ledgers.SIZE_WARN

    monkeypatch.setattr(ledgers, "LEDGERS", tuple(
        dataclasses.replace(item, max_bytes=100)
        if item.name == "watchdog-findings" else item
        for item in ledgers.LEDGERS))
    now = datetime.fromtimestamp(NOW, tz=timezone.utc)
    old = datetime.fromtimestamp(NOW - 8 * 86400, tz=timezone.utc).isoformat()
    (tmp_path / "watchdog-findings.jsonl").write_text(
        json.dumps({"v": 1, "ts": old, "condition": "accounts", "pad": "x" * 200}) + "\n",
        encoding="utf-8")
    row = {r["name"]: r for r in ledgers.status(tmp_path, now)}["watchdog-findings"]
    assert row["age_overdue"] and row["over_cap"] and row["overdue"]


# --- the narrow restart pass -----------------------------------------------------


def _write_stale_lane(tmp_path, pid=4242, started=111.0):
    lanes = tmp_path / "lanes"
    lanes.mkdir(exist_ok=True)
    hb = lanes / "build.heartbeat.json"
    hb.write_text(json.dumps({"pid": pid, "started": started, "at": _iso(900)}),
                  encoding="utf-8")
    return hb


def test_core_kill_config_defaults_off_and_bool_overrides_are_read():
    cfg = ci._cfg(SimpleNamespace(core={}))
    assert cfg["watchdog_kill"] is False
    assert cfg["watchdog_kill_dry_run"] is False
    assert cfg["watchdog_kill_backoff_s"] == 3600
    cfg = ci._cfg(SimpleNamespace(core={"watchdog_kill": True,
                                        "watchdog_kill_dry_run": True,
                                        "watchdog_kill_backoff_s": 30}))
    assert cfg["watchdog_kill"] is True
    assert cfg["watchdog_kill_dry_run"] is True
    assert cfg["watchdog_kill_backoff_s"] == 30


def test_kill_disabled_by_default_records_disabled_and_never_kills(tmp_path):
    _write_stale_lane(tmp_path)
    killed = []
    seams = _seams(tmp_path, kill_tree=lambda pid: killed.append(pid) or True)
    wd.run_once(_settings(tmp_path), seams)
    assert killed == []
    records, _bad = ledgers.read(tmp_path, "watchdog-findings")
    assert any(r.get("restart") == "disabled" and "watchdog_kill" in r.get("why", "")
               for r in records)


def test_kill_dry_run_records_would_kill_and_never_kills(tmp_path):
    _write_stale_lane(tmp_path)
    killed = []
    seams = _seams(tmp_path, kill_tree=lambda pid: killed.append(pid) or True)
    settings = _settings(tmp_path, {"watchdog_kill": True,
                                    "watchdog_kill_dry_run": True})
    wd.run_once(settings, seams)
    assert killed == []
    records, _bad = ledgers.read(tmp_path, "watchdog-findings")
    assert any(r.get("restart") == "dry-run" and r.get("would_kill") is True
               and r.get("pid") == 4242 for r in records)


def test_kill_backoff_is_per_target_and_persists_in_watchdog_state(tmp_path):
    hb = _write_stale_lane(tmp_path)
    clock = {"now": NOW}
    killed = []
    seams = _seams(tmp_path, now=lambda: clock["now"],
                   kill_tree=lambda pid: killed.append(pid) or True)
    settings = _settings(tmp_path, {"watchdog_kill": True,
                                    "watchdog_kill_backoff_s": 3600})
    wd.run_once(settings, seams)
    assert killed == [4242]

    # A replacement process is a different target and is not suppressed.
    hb.write_text(json.dumps({"pid": 4243, "started": 112.0, "at": _iso(900)}),
                  encoding="utf-8")
    wd.run_once(settings, seams)
    assert killed == [4242, 4243]

    # The same target inside its backoff window is not killed twice; after the
    # window the durable state allows one fresh attempt.
    wd.run_once(settings, seams)
    assert killed == [4242, 4243]
    state = json.loads((tmp_path / "watchdog-state.json").read_text(encoding="utf-8"))
    assert any("4243" in key for key in state["restart_attempts"])
    clock["now"] += 3601
    wd.run_once(settings, seams)
    assert killed == [4242, 4243, 4243]


def test_stale_lane_is_restarted_once_verified(tmp_path):
    lanes = tmp_path / "lanes"
    lanes.mkdir()
    hb = lanes / "build.heartbeat.json"
    body = {"pid": 4242, "started": 111.0, "at": _iso(900)}
    hb.write_text(json.dumps(body), encoding="utf-8")
    killed = []
    seams = _seams(tmp_path, kill_tree=lambda pid: killed.append(pid) or True)
    wd.run_once(_settings(tmp_path, {"alert_grace_passes": 99,
                                     "watchdog_kill": True}), seams,
                lambda *a, **k: "sent")
    assert killed == [4242]


def test_live_but_quiet_lane_is_never_restarted(tmp_path):
    """A live lane whose heartbeat is fresh is fine; one that beats between the
    decision and the kill is a progress signal, not a corpse."""
    lanes = tmp_path / "lanes"
    lanes.mkdir()
    hb = lanes / "build.heartbeat.json"
    hb.write_text(json.dumps({"pid": 4242, "started": 111.0, "at": _iso(10)}),
                  encoding="utf-8")
    killed = []
    seams = _seams(tmp_path, kill_tree=lambda pid: killed.append(pid) or True)
    wd.run_once(_settings(tmp_path), seams)
    assert killed == []                                  # fresh heartbeat: no finding

    # Now the heartbeat is stale at decision time but advances before the kill:
    # read_json is consulted twice per pass - the decision read sees the stale
    # stamp, the pre-kill re-read sees the new one.
    hb.write_text(json.dumps({"pid": 4242, "started": 111.0, "at": _iso(900)}),
                  encoding="utf-8")
    original = ci._read_json
    calls = {"n": 0}

    def staged(path):
        calls["n"] += 1
        rec = original(path)
        if calls["n"] > 1 and rec is not None and "at" in rec \
                and Path(path).name == "build.heartbeat.json":
            rec = dict(rec)
            rec["at"] = _iso(0)
        return rec
    seams = _seams(tmp_path, read_json=staged,
                   kill_tree=lambda pid: killed.append(pid) or True)
    wd.run_once(_settings(tmp_path, {"watchdog_kill": True}), seams)
    assert killed == []                                  # progress signal honoured


def test_reused_pid_is_never_killed(tmp_path):
    """The pid in a stale record now belongs to a different process (recorded
    `started` no longer matches) - the pid_alive seam answers False and the
    watchdog leaves it alone."""
    lanes = tmp_path / "lanes"
    lanes.mkdir()
    (lanes / "build.heartbeat.json").write_text(json.dumps(
        {"pid": 4242, "started": 111.0, "at": _iso(900)}), encoding="utf-8")
    killed = []
    seams = _seams(tmp_path, pid_alive=lambda pid, started=None: False,
                   kill_tree=lambda pid: killed.append(pid) or True)
    wd.run_once(_settings(tmp_path, {"watchdog_kill": True}), seams)
    assert killed == []


def _process_paths(*paths):
    """A `run` seam whose process probe reports these executable paths."""
    def run(argv):
        if "Win32_Process" in " ".join(argv):
            return 0, "".join(f"{p}\n" for p in paths)
        if argv[0] == "tasklist":
            return 0, '"agentflow.exe","123","Console","1","10 K"\n'
        return 0, ""
    return run


def test_exe_locked_probe_uses_restart_manager_not_a_write_open(tmp_path, monkeypatch):
    """The hardening finding itself: the probe enumerates holders and never
    opens agentflow.exe for append/write, so probing it cannot false-lock it."""
    from agentflow_loop import exe_in_use
    exe = _fake_venv(tmp_path) / ("Scripts" if os.name == "nt" else "bin") / \
        ("agentflow.exe" if os.name == "nt" else "agentflow")
    holders = []
    monkeypatch.setattr(exe_in_use, "restart_manager_holders", lambda path: holders)

    def no_write_open(*args, **kwargs):
        raise AssertionError("the exe lock probe opened the file")

    monkeypatch.setattr(ci.os, "open", no_write_open)
    assert ci._exe_locked(exe) is False
    holders.append(os.getpid())
    assert ci._exe_locked(exe) is True
    monkeypatch.setattr(exe_in_use, "restart_manager_holders", lambda path: None)
    assert ci._exe_locked(exe) is None


@pytest.mark.windows_only(reason="only Windows locks a running exe")
def test_restart_manager_probe_does_not_trip_on_self_invocation(tmp_path, monkeypatch):
    """Run through this same agentflow.exe, the Restart Manager sees this process
    as a holder and the exact-path process check classifies it as in use, not a
    half-finished sync."""
    from agentflow_loop import exe_in_use
    venv = _fake_venv(tmp_path)
    exe = venv / "Scripts" / "agentflow.exe"
    monkeypatch.setattr(exe_in_use, "restart_manager_holders",
                        lambda path: [os.getpid()])
    f = ci.check_venv(venv, run=_process_paths(str(exe).upper()),
                      exe_locked=ci._exe_locked)
    assert f.ok, f.text
    assert "in use by a running command" in f.text


@pytest.mark.windows_only(reason="only Windows locks a running exe")
def test_venv_exe_held_by_a_running_agentflow_command_is_not_mid_sync(tmp_path):
    venv = _fake_venv(tmp_path)
    exe = venv / "Scripts" / "agentflow.exe"
    f = ci.check_venv(venv, run=_process_paths(str(exe).upper()),
                      exe_locked=lambda p: True)
    assert f.ok, f.text
    assert "in use by a running command" in f.text and "not locked" not in f.text


@pytest.mark.windows_only(reason="only Windows locks a running exe")
def test_another_checkouts_agentflow_does_not_hide_a_half_finished_sync(tmp_path):
    other = tmp_path / "other" / ".venv" / "Scripts" / "agentflow.exe"
    other.parent.mkdir(parents=True)
    other.write_text("x")
    f = ci.check_venv(_fake_venv(tmp_path), run=_process_paths(other),
                      exe_locked=lambda p: True)
    assert not f.ok and "locked mid-sync" in f.text


def test_supervisor_beat_older_than_the_process_counts_from_its_start(tmp_path):
    """A leftover heartbeat from an earlier run says nothing about a process
    that started seconds ago: no kill until it has had the stale window."""
    (tmp_path / "shell.pid").write_text(
        json.dumps({"pid": 99, "started": NOW - 5}), encoding="utf-8")
    (tmp_path / "shell-heartbeat.json").write_text(
        json.dumps({"pid": 98, "at": _iso(3600)}), encoding="utf-8")
    killed = []
    seams = _seams(tmp_path, kill_tree=lambda pid: killed.append(pid) or True)
    findings = wd.run_once(_settings(tmp_path), seams)
    assert _find(findings, "supervisor").ok and killed == []


def test_supervisor_that_never_beats_is_still_stale_in_time(tmp_path):
    (tmp_path / "shell.pid").write_text(
        json.dumps({"pid": 99, "started": NOW - 900}), encoding="utf-8")
    (tmp_path / "shell-heartbeat.json").write_text(
        json.dumps({"pid": 98, "at": _iso(3600)}), encoding="utf-8")
    f = _find(ci.run_all(_settings(tmp_path), _seams(tmp_path)), "supervisor")
    assert not f.ok and f.restart


def test_a_garbage_start_time_in_the_pid_file_does_not_break_the_check(tmp_path):
    (tmp_path / "shell.pid").write_text(json.dumps({"pid": 99, "started": "garbage"}), encoding="utf-8")
    (tmp_path / "shell-heartbeat.json").write_text(json.dumps({"pid": 99, "at": _iso(900)}), encoding="utf-8")
    killed = []
    seams = _seams(tmp_path, kill_tree=lambda pid: killed.append(pid) or True)
    f = _find(ci.run_all(_settings(tmp_path), seams), "supervisor")
    assert not f.ok and "check itself failed" not in f.text      # stale, counted from 0 - not a crash
    wd.run_once(_settings(tmp_path, {"watchdog_kill": True}), seams)
    assert killed == []                                          # and never killed on an unprovable identity
