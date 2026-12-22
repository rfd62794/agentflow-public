"""The independent watchdog: the checks stay pure reads, the alert machine
dedupes/escalates/clears, and the one approved actuation - the wedged-pulse
kill - only fires on a proven wedge.

Every process handle and every machine read is a seam-injected fake: no test
touches a real process or a file outside its tmp state_dir."""

import json
import os
import time
from datetime import datetime
from types import SimpleNamespace

import pytest

from agentflow_loop import core_invariants as ci
from agentflow_loop import independent_watchdog as iw
from agentflow_loop import ledgers


def _settings(tmp_path, **over):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    log = tmp_path / "agentflow.log"
    log.touch()
    settings = SimpleNamespace(
        name="testinstall",
        workspace=ws,
        state_dir=tmp_path,
        lock_file=tmp_path / "tick.lock",
        log_file=log,
        notifier="none",
        watchdog={},
        pulse=SimpleNamespace(tick_hard_budget_s=2400),
    )
    for key, value in over.items():
        setattr(settings, key, value)
    return settings


def _seams(tmp_path, clock, procs=(), **over):
    """Real file reads/mtimes against tmp_path plus fake process and resource
    probes. `procs` is the fake pulse process table; `kills` records every
    kill_tree call."""
    kills = []
    alive = {}
    started_at = {}
    for proc in procs:
        alive[int(proc["pid"])] = True
        started_at[int(proc["pid"])] = proc.get("started")
    seams = SimpleNamespace(
        now=lambda: clock[0],
        stat_mtime=iw._stat_mtime,
        read_json=ci._read_json,
        read_text=lambda path: None,
        pid_alive=lambda pid, started=None: alive.get(int(pid), False),
        kill_tree=lambda pid: kills.append(int(pid)) or True,
        pulse_procs=lambda: [dict(p) for p in procs],
        task_info=lambda name: {"status": "Running", "last_result": "0"},
        claude_age=lambda now_dt: None,
        sessions=lambda: {},
        cursor_path=lambda name: tmp_path / f"cursor-{name}",
        scan=lambda ws: (),
        last_runs=lambda: {},
        free_ram_gb=lambda: 8.0,
        ram_floor_gb=lambda: 4.0,
        state_free_gb=lambda: 50.0,
        disk_floor_gb=lambda: 10.0,
    )
    for key, value in over.items():
        setattr(seams, key, value)
    return seams, kills


def _aged(path, at):
    os.utime(path, (at, at))


def _write(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")


def _fresh_world(settings, clock):
    """A healthy machine: recent marks on every file the watchdog watches."""
    _aged(settings.log_file, clock[0] - 10)
    levels = settings.state_dir / "levels.json"
    levels.write_text("{}")
    _aged(levels, clock[0] - 30)


# --- the fault injection: a wedged pulse -----------------------------------------


def test_a_wedged_pulse_is_detected_alerted_once_and_killed_after_the_threshold(tmp_path):
    """Heartbeat and every progress mark frozen while the pulse tree stays
    alive: detected on the first pass, alerted once (deduped), and killed only
    once restart_wedge_passes consecutive wedged verdicts are proven."""
    settings = _settings(tmp_path)
    clock = [time.time()]
    proc = {"pid": 4321, "started": clock[0] - 4000,
            "cmdline": "pythonw af_direct.py pulse"}
    _write(tmp_path / "tick.heartbeat.json",
           {"pid": 4321, "step": "flow", "step_started": clock[0] - 3900,
            "beat_at": clock[0] - 2000})
    levels = tmp_path / "levels.json"
    levels.write_text("{}")
    _aged(levels, clock[0] - 2000)
    _aged(settings.log_file, clock[0] - 2000)
    seams, kills = _seams(tmp_path, clock, procs=[proc])
    notes = []

    findings = iw.run_once(settings, seams, notify=notes.append)
    wedge = next(f for f in findings if f.key == "pulse-wedged")
    assert not wedge.ok and "wedged" in wedge.text
    assert kills == []                                    # detected, not yet killed
    assert len([n for n in notes if "wedged" in str(n)]) == 1

    clock[0] += 180
    iw.run_once(settings, seams, notify=notes.append)     # pass 2 of 2 -> the kill
    assert kills == [4321]
    # still deduped: one detection page + the kill notice, no re-page
    assert len([n for n in notes if "wedged" in str(n) and "killed" not in str(n)]) == 1

    records, _bad = ledgers.read(tmp_path, iw.FINDINGS_LEDGER)
    killed = [r for r in records if r.get("restart") == "killed"]
    assert killed and killed[0]["pid"] == 4321
    assert any("wedged" in str(n) and "relaunch" in str(n) for n in notes)


def test_the_kill_aims_at_the_launcher_chain_root(tmp_path):
    """The af_direct launcher and its pulse child are one tree: taskkill /T on
    the root ends both, so the child is never a separate kill target."""
    settings = _settings(tmp_path, watchdog={"restart_wedge_passes": 1})
    clock = [time.time()]
    parent = {"pid": 4000, "ppid": 1, "started": clock[0] - 4000,
              "cmdline": "pythonw af_direct.py pulse"}
    child = {"pid": 4001, "ppid": 4000, "started": clock[0] - 3900,
             "cmdline": "python -m agentflow_loop.cli pulse"}
    _aged(settings.log_file, clock[0] - 9000)
    seams, kills = _seams(tmp_path, clock, procs=[parent, child])
    iw.run_once(settings, seams, notify=lambda *a, **k: None)
    assert kills == [4000]


def test_a_live_but_quiet_pulse_is_never_killed(tmp_path):
    """The heartbeat file went quiet - the fail mode that motivated the whole
    watchdog - but the pass's own writes still move. A progressing pulse is
    not a kill target, ever."""
    settings = _settings(tmp_path)
    clock = [time.time()]
    proc = {"pid": 4321, "started": clock[0] - 4000,
            "cmdline": "pythonw af_direct.py pulse"}
    _write(tmp_path / "tick.heartbeat.json", {"pid": 4321, "beat_at": clock[0] - 5000})
    levels = tmp_path / "levels.json"
    levels.write_text("{}")
    _aged(levels, clock[0] - 30)
    _aged(settings.log_file, clock[0] - 30)
    seams, kills = _seams(tmp_path, clock, procs=[proc])
    for _ in range(4):
        iw.run_once(settings, seams, notify=lambda *a, **k: None)
        clock[0] += 60
    assert kills == []


def test_a_pulse_without_a_provable_start_time_is_never_killed(tmp_path):
    """A pid with no readable start time cannot be proven to be our pulse - a
    reused pid is a different process. It is skipped, logged, never killed."""
    settings = _settings(tmp_path, watchdog={"restart_wedge_passes": 1})
    clock = [time.time()]
    proc = {"pid": 4321, "started": None, "cmdline": "pythonw af_direct.py pulse"}
    _aged(settings.log_file, clock[0] - 9000)
    seams, kills = _seams(tmp_path, clock, procs=[proc])
    for _ in range(4):
        clock[0] += 60
        iw.run_once(settings, seams, notify=lambda *a, **k: None)
    assert kills == []
    records, _bad = ledgers.read(tmp_path, iw.FINDINGS_LEDGER)
    assert any(r.get("restart") == "skipped" and "prove" in str(r.get("why"))
               for r in records)


def test_stale_marks_with_no_pulse_proc_are_not_a_wedge(tmp_path):
    """A down pulse is the task scheduler's problem (the task rows report it) -
    'wedged' requires a LIVE process, so nothing is killed and the wedge row
    stays ok."""
    settings = _settings(tmp_path)
    clock = [time.time()]
    levels = tmp_path / "levels.json"
    levels.write_text("{}")
    _aged(levels, clock[0] - 9000)
    _aged(settings.log_file, clock[0] - 9000)
    seams, kills = _seams(tmp_path, clock, procs=[])
    findings = iw.run_once(settings, seams, notify=lambda *a, **k: None)
    assert kills == []
    assert next(f for f in findings if f.key == "pulse-wedged").ok
    assert not next(f for f in findings if f.key == "levels").ok


def test_a_just_started_pulse_is_given_time(tmp_path):
    """Marks are frozen but the pulse proc only just launched - its own start
    is a progress signal inside the window, so it is never a kill target."""
    settings = _settings(tmp_path, watchdog={"restart_wedge_passes": 1})
    clock = [time.time()]
    proc = {"pid": 4321, "started": clock[0] - 60,
            "cmdline": "pythonw af_direct.py pulse"}
    _aged(settings.log_file, clock[0] - 9000)
    levels = tmp_path / "levels.json"
    levels.write_text("{}")
    _aged(levels, clock[0] - 9000)
    seams, kills = _seams(tmp_path, clock, procs=[proc])
    iw.run_once(settings, seams, notify=lambda *a, **k: None)
    assert kills == []


# --- the alert machine ------------------------------------------------------------


def test_alerts_dedupe_escalate_and_clear(tmp_path):
    settings = _settings(tmp_path, watchdog={"escalate_every_passes": 3})
    clock = [time.time()]
    _fresh_world(settings, clock)
    seams, _kills = _seams(tmp_path, clock, claude_age=lambda now_dt: 3600)
    notes = []
    for _ in range(4):
        iw.run_once(settings, seams, notify=notes.append)
        clock[0] += 180
    alerts = [n for n in notes if "overseer" in str(n)
              and "cleared" not in str(n) and "ESCALATING" not in str(n)]
    escalations = [n for n in notes if "ESCALATING" in str(n)]
    assert len(alerts) == 1                       # deduped after the first page
    assert len(escalations) == 1                  # one urgent re-page at the streak

    seams.claude_age = lambda now_dt: 60          # the overseer comes back
    iw.run_once(settings, seams, notify=notes.append)
    assert any("cleared" in str(n) for n in notes)
    state = iw._load_state(tmp_path)
    assert "overseer" not in state["conditions"]


def test_grace_passes_delay_the_first_alert(tmp_path):
    settings = _settings(tmp_path, watchdog={"alert_grace_passes": 3})
    clock = [time.time()]
    _fresh_world(settings, clock)
    seams, _kills = _seams(tmp_path, clock, claude_age=lambda now_dt: 3600)
    notes = []
    iw.run_once(settings, seams, notify=notes.append)
    iw.run_once(settings, seams, notify=notes.append)
    assert not notes                              # under the grace: silent
    iw.run_once(settings, seams, notify=notes.append)
    assert len(notes) == 1                        # third failing pass pages


# --- the report-only checks --------------------------------------------------------


def test_an_in_progress_row_with_a_dead_child_flags_after_ten_minutes(tmp_path):
    """Plan G6: a dead run record under the 10-minute floor is noise; past it,
    a finding. The watchdog keeps its own first-seen clock so the age counts
    even while the pulse is down."""
    settings = _settings(tmp_path)
    clock = [time.time()]
    _fresh_world(settings, clock)
    directive = SimpleNamespace(
        queue_label="In progress", repo="Repo",
        path=settings.workspace / "Repo" / "docs" / "directives" / "Foo.md",
        assigned_to="claude")
    runs = {("repo", "foo.md"): {"pid": 777, "proc_started": clock[0] - 7200}}
    seams, _kills = _seams(tmp_path, clock, scan=lambda ws: (directive,),
                           last_runs=lambda: dict(runs))
    findings = iw.run_once(settings, seams, notify=lambda *a, **k: None)
    assert next(f for f in findings if f.key == "dead:Repo/Foo.md").ok

    clock[0] += 700
    findings = iw.run_once(settings, seams, notify=lambda *a, **k: None)
    row = next(f for f in findings if f.key == "dead:Repo/Foo.md")
    assert not row.ok and "child is dead" in row.text


def test_a_dead_row_forgot_about_clears(tmp_path):
    """A dead row that came alive (or left In progress) drops its first-seen
    clock - a re-death starts the ten minutes over."""
    settings = _settings(tmp_path)
    clock = [time.time()]
    _fresh_world(settings, clock)
    directive = SimpleNamespace(
        queue_label="In progress", repo="Repo",
        path=settings.workspace / "Repo" / "docs" / "directives" / "Foo.md",
        assigned_to="claude")
    runs = {("repo", "foo.md"): {"pid": 777, "proc_started": clock[0] - 7200}}
    seams, _kills = _seams(tmp_path, clock, scan=lambda ws: (directive,),
                           last_runs=lambda: dict(runs))
    iw.run_once(settings, seams, notify=lambda *a, **k: None)
    assert iw._load_state(tmp_path)["dead_rows"]

    seams.scan = lambda ws: ()                    # the row left In progress
    iw.run_once(settings, seams, notify=lambda *a, **k: None)
    assert iw._load_state(tmp_path)["dead_rows"] == {}


def test_the_read_path_writes_nothing(tmp_path):
    """`agentflow watchdog` bare: no state file, no ledger, no lock, no
    heartbeat, no advance of the pulse task's refusal streak."""
    settings = _settings(tmp_path)
    clock = [time.time()]
    _fresh_world(settings, clock)
    seams, _kills = _seams(
        tmp_path, clock,
        task_info=lambda name: {"status": "Running", "last_result": "0x800710E0"})
    findings = iw.once(settings, seams)
    assert findings
    assert not (tmp_path / iw.STATE_FILE).exists()
    assert not (tmp_path / iw.LOCK_FILE).exists()
    assert not (tmp_path / iw.HEARTBEAT_FILE).exists()
    assert not (tmp_path / "pulse-task.json").exists()
    assert not (tmp_path / "independent-watchdog.jsonl").exists()


# --- the scheduled task's one-shot pass ---------------------------------------------


def test_apply_once_writes_its_own_heartbeat_and_holds_the_lock(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    clock = [time.time()]
    seams, _kills = _seams(tmp_path, clock)
    held = []

    def run_once(*a, **k):
        held.append(json.loads((tmp_path / iw.LOCK_FILE).read_text(encoding="utf-8")))
        return []

    monkeypatch.setattr(iw, "run_once", run_once)
    process = SimpleNamespace(pid_alive=lambda pid, started=None: False,
                              process_started=lambda pid: 12.5)
    iw.apply_once(settings, seams, notify=lambda *a, **k: None, process=process)
    assert held == [{"pid": os.getpid(), "started": 12.5}]
    assert not (tmp_path / iw.LOCK_FILE).exists()          # released on the way out
    heart = json.loads((tmp_path / iw.HEARTBEAT_FILE).read_text(encoding="utf-8"))
    assert heart["pid"] == os.getpid() and heart["proc_started"] == 12.5


def test_apply_once_refuses_to_run_beside_a_live_rival(tmp_path, monkeypatch):
    """A second firing racing a pass in flight is a quiet no-op - the lock's
    live owner wins."""
    settings = _settings(tmp_path)
    clock = [time.time()]
    seams, _kills = _seams(tmp_path, clock)
    _write(tmp_path / iw.LOCK_FILE, {"pid": 9_999_999, "started": 1.0})
    monkeypatch.setattr(iw, "run_once",
                        lambda *a, **k: pytest.fail("two watchdogs ran a pass"))
    process = SimpleNamespace(pid_alive=lambda pid, started=None: True,
                              process_started=lambda pid: 1.0)
    assert iw.apply_once(settings, seams, notify=lambda *a, **k: None,
                         process=process) == []
    assert (tmp_path / iw.LOCK_FILE).exists()


def test_apply_once_reclaims_a_dead_owners_lock(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    clock = [time.time()]
    seams, _kills = _seams(tmp_path, clock)
    _write(tmp_path / iw.LOCK_FILE, {"pid": 9_999_999, "started": 1.0})
    held = []

    def run_once(*a, **k):
        held.append(json.loads((tmp_path / iw.LOCK_FILE).read_text(encoding="utf-8"))["pid"])
        return []

    monkeypatch.setattr(iw, "run_once", run_once)
    process = SimpleNamespace(pid_alive=lambda pid, started=None: False,
                              process_started=lambda pid: 12.5)
    iw.apply_once(settings, seams, notify=lambda *a, **k: None, process=process)
    assert held == [os.getpid()]


# --- the rest of the checks ---------------------------------------------------------


def test_a_hung_tick_reports_but_the_watchdog_never_takes_the_lock(tmp_path):
    """The hung-tick read is the pulse's own hung_tick_report - reported while
    the pulse is down; the lock takeover stays liveness's job."""
    settings = _settings(tmp_path)
    clock = [time.time()]
    _fresh_world(settings, clock)
    _write(settings.lock_file, {"pid": 555, "started": clock[0] - 5000})
    _write(tmp_path / "tick.heartbeat.json",
           {"pid": 555, "step": "verify", "step_started": clock[0] - 4000,
            "beat_at": clock[0] - 3000})
    alive = {555: True}
    seams, _kills = _seams(tmp_path, clock,
                           pid_alive=lambda pid, started=None: alive.get(int(pid), False))
    findings = iw.once(settings, seams)
    row = next(f for f in findings if f.key == "tick")
    assert not row.ok and "hung" in row.text


def test_free_resources_and_hard_stop_streaks_are_findings(tmp_path):
    settings = _settings(tmp_path)
    clock = [time.time()]
    _fresh_world(settings, clock)
    _write(tmp_path / "levels.json",
           {"hard_stops": {"verify": {"streak": 3, "step": "run"}},
            "skipped": {}})
    _aged(tmp_path / "levels.json", clock[0] - 30)
    seams, _kills = _seams(tmp_path, clock, free_ram_gb=lambda: 1.5)
    findings = iw.once(settings, seams)
    assert not next(f for f in findings if f.key == "ram").ok
    hardstop = next(f for f in findings if f.key == "hardstop:verify")
    assert not hardstop.ok and "hard-stopped 3" in hardstop.text
