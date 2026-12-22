"""tools/cloud/vm_idle_shutdown.py: the verify VM powers itself off only when no gate runs
and none has run for the idle limit (Robert, 2026-12-13 01:04Z; RULES.md "Idle by default,
cheapest first", F-19). A gate is a live lane `started` marker or a live `run --` wrapper;
the lane timer's idle polling is not. Pure decision tests plus the wrapper and the timer
entry with the poweroff and the metadata PUT replaced; nothing here powers anything off."""

import importlib.util
import json
import os
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
TOOL = ROOT / "tools" / "cloud" / "vm_idle_shutdown.py"
UNITS = ROOT / "tools" / "cloud" / "systemd"

spec = importlib.util.spec_from_file_location("vm_idle_shutdown_t", TOOL)
vm = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = vm                 # dataclasses look their module up by name
spec.loader.exec_module(vm)

NOW = 1_800_000_000.0
LIMIT = 20 * 60.0
BOOT = "boot-a"
H = 3600.0


def _decide(**over):
    facts = {"now": NOW, "idle_limit_s": LIMIT, "boot_id": BOOT, "boot_at": NOW - 86400,
             "jobs": [], "last": None, "touched_at": None, "last_busy_at": None,
             "markers": [], "wrappers": []}
    facts.update(over)
    return vm.decide(**facts)


def _marker(at=NOW - 600, pid=4242, alive=True, pid_started=None, proc_started="same"):
    started = (at - 2) if pid_started is None else pid_started
    m = {"pid": pid, "at": at, "limit_s": 1800.0, "pid_alive": alive, "pid_started": started}
    if proc_started == "same":
        m["proc_started"] = started
    elif proc_started is not None:
        m["proc_started"] = proc_started
    return m


# ---- what counts as a gate ---------------------------------------------------------------

def test_a_live_started_marker_keeps_the_vm_up_even_long_idle():
    d = _decide(markers=[_marker()])
    assert d.action == "stay" and d.busy and "started marker" in d.reason


@pytest.mark.parametrize("marker", [
    _marker(alive=False),                                 # the serve died
    _marker(pid_started=NOW - 60, proc_started=None),     # pid recycled after the marker
    _marker(proc_started=NOW - 5000),                     # not the process that wrote it
    _marker(at=NOW - 90000),                              # written before this boot
    {"pid": "x", "pid_alive": True},
    "nonsense",
])
def test_a_marker_that_proves_nothing_does_not_hold_the_vm(marker):
    d = _decide(markers=[marker])
    assert d.action == "shutdown" and not d.busy


def test_the_lane_timers_idle_polling_is_not_a_gate(tmp_path):
    proc = _proc(tmp_path, {11: ["python", "-m", "pytest", "-q"],
                            12: ["/home/verify/.local/bin/uv", "run", "agentflow", "verify-lane"],
                            13: ["python3", "-m", "agentflow", "verify", "x"],
                            14: ["python3", "/opt/a/vm_idle_shutdown.py", "check", "--apply"],
                            15: ["bash", "-c", "echo vm_idle_shutdown.py run"],
                            16: ["python3", "/opt/a/vm_idle_shutdown.py", "--state", "/s",
                                 "run", "--", "make"],
                            17: ["python3", "vm_idle_shutdown.py", "--idle-minutes=5", "run"]})
    found = vm.wrapper_processes(proc, skip_pids={17})
    assert [w["pid"] for w in found] == [16]
    facts = vm.gather(tmp_path / "state", now=NOW, proc=proc, lane_state=tmp_path / "lane")
    assert facts["markers"] == []
    assert vm.decide(idle_limit_s=LIMIT, **dict(facts, wrappers=[])).busy is False


def test_a_live_wrapper_heartbeat_or_process_keeps_the_vm_up():
    job = {"pid": 7, "boot_id": BOOT, "updated_at": NOW - 30, "pid_alive": False}
    assert _decide(jobs=[job]).action == "stay"
    job = {"pid": 7, "boot_id": BOOT, "updated_at": NOW - 9999, "pid_alive": True}
    assert _decide(jobs=[job]).busy
    assert _decide(wrappers=[{"pid": 9, "started": NOW - 60}]).busy


def test_a_heartbeat_from_before_a_reboot_does_not_hold_the_vm():
    stale = {"pid": 7, "boot_id": "boot-old", "updated_at": NOW - 10, "pid_alive": True}
    assert _decide(jobs=[stale], boot_at=NOW - 25 * 60).action == "shutdown"


# ---- the idle clock ----------------------------------------------------------------------

def test_a_recent_finish_within_the_limit_stays():
    d = _decide(last={"finished_at": NOW - 5 * 60})
    assert d.action == "stay" and not d.busy and d.idle_for_s == pytest.approx(300)


def test_idle_past_the_limit_shuts_down():
    d = _decide(last={"finished_at": NOW - 21 * 60})
    assert d.action == "shutdown" and not d.busy and not d.backstop


def test_a_fresh_boot_or_a_touch_gives_the_serve_time_to_claim():
    assert _decide(boot_at=NOW - 60).action == "stay"
    assert _decide(touched_at=NOW - 120, last={"finished_at": NOW - 86000}).action == "stay"


def test_the_watcher_remembers_the_last_time_it_saw_a_gate():
    assert _decide(last_busy_at=NOW - 60).action == "stay"
    assert _decide(last_busy_at=NOW - 3600).action == "shutdown"


def test_a_stale_heartbeat_of_this_boot_counts_as_activity_not_as_a_job():
    stale = {"pid": 7, "boot_id": BOOT, "updated_at": NOW - 10 * 60, "pid_alive": False}
    d = _decide(jobs=[stale])
    assert d.action == "stay" and not d.busy


def test_clock_skew_backwards_stays_and_far_future_is_ignored():
    d = _decide(last={"finished_at": NOW + 120})
    assert d.action == "stay" and d.idle_for_s == 0
    d = _decide(last={"finished_at": NOW + 10 ** 9},
                jobs=[{"pid": 1, "boot_id": BOOT, "updated_at": NOW + 10 ** 9}])
    assert d.action == "shutdown"


def test_no_readable_time_at_all_stays_up():
    assert _decide(boot_at=None).action == "stay"


# ---- the backstop ------------------------------------------------------------------------

def test_busy_for_hours_with_no_new_marker_powers_off_by_the_backstop():
    job = {"pid": 7, "boot_id": BOOT, "updated_at": NOW, "pid_alive": True,
           "started_at": NOW - 7 * H}
    d = _decide(jobs=[job], busy_since=NOW - 7 * H, last_progress_at=NOW - 7 * H)
    assert d.action == "shutdown" and d.backstop and d.busy and "backstop" in d.reason


def test_the_backstop_never_cuts_a_gate_whose_marker_is_younger_than_it():
    stuck = {"pid": 7, "boot_id": BOOT, "updated_at": NOW, "pid_alive": True,
             "started_at": NOW - 8 * H}
    d = _decide(jobs=[stuck], markers=[_marker(at=NOW - 2 * H)], busy_since=NOW - 8 * H)
    assert d.action == "stay" and not d.backstop


def test_an_old_marker_alone_past_the_backstop_is_cut():
    d = _decide(markers=[_marker(at=NOW - 7 * H)], busy_since=NOW - 7 * H)
    assert d.action == "shutdown" and d.backstop


def test_progress_resets_the_backstop_and_a_short_busy_spell_never_trips_it():
    job = {"pid": 7, "boot_id": BOOT, "updated_at": NOW, "pid_alive": True,
           "started_at": NOW - 7 * H}
    assert _decide(jobs=[job], busy_since=NOW - 7 * H,
                   last_progress_at=NOW - 1 * H).action == "stay"
    assert _decide(jobs=[job], busy_since=NOW - 1 * H).action == "stay"
    d = _decide(jobs=[job], busy_since=None)
    assert d.action == "stay" and d.busy_since == NOW


def test_limits_are_capped():
    assert vm._limit_s(types.SimpleNamespace(idle_minutes=90)) == 20 * 60
    assert vm._limit_s(types.SimpleNamespace(idle_minutes=-5)) == 0
    assert vm._backstop_s(types.SimpleNamespace(backstop_hours=None)) == 6 * H
    assert vm._backstop_s(types.SimpleNamespace(backstop_hours=99)) == 24 * H


def test_status_uses_the_limit_the_timer_last_used(tmp_path):
    (tmp_path / "watcher.json").write_text(json.dumps({"idle_limit_s": 600.0}))
    assert vm._limit_s(types.SimpleNamespace(idle_minutes=None), tmp_path) == 600.0
    assert vm._limit_s(types.SimpleNamespace(idle_minutes=None), tmp_path / "x") == 1200.0


# ---- reading the machine -----------------------------------------------------------------

def _hz():
    # The same fallback pid_started itself uses: /proc tick values are SC_CLK_TCK
    # on POSIX; there is no sysconf on Windows, where the fake /proc this fixture
    # writes is read back through the tool's own default of 100.
    return os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100


def _proc(tmp_path, procs, starts=None):
    proc = tmp_path / "proc"
    (proc / "sys/kernel/random").mkdir(parents=True)
    (proc / "sys/kernel/random/boot_id").write_text(BOOT + "\n")
    btime = int(NOW - 7200)
    (proc / "stat").write_text(f"cpu 1 2 3\nbtime {btime}\n")
    for pid, cmd in procs.items():
        (proc / str(pid)).mkdir()
        (proc / str(pid) / "cmdline").write_bytes(b"\0".join(c.encode() for c in cmd))
        at = (starts or {}).get(pid, NOW - 3600)
        ticks = int((at - btime) * _hz())
        (proc / str(pid) / "stat").write_text(
            f"{pid} (py thon) S " + " ".join(["0"] * 18) + f" {ticks} 0 0\n")
    return proc


def test_pid_started_reads_proc_stat(tmp_path):
    proc = _proc(tmp_path, {5: ["x"]}, starts={5: NOW - 100})
    assert vm.pid_started(5, proc) == pytest.approx(NOW - 100, abs=0.05)
    assert vm.pid_started(6, proc) is None and vm.pid_started(True, proc) is None


def test_gather_reads_markers_jobs_and_per_user_files(tmp_path):
    proc = _proc(tmp_path, {77: ["sleep", "100"], 90: ["uv", "run", "agentflow", "verify-lane"]},
                 starts={90: NOW - 300})
    state, lane = tmp_path / "state", tmp_path / "lane"
    (state / "jobs").mkdir(parents=True)
    (state / "jobs" / "77.json").write_text(json.dumps(
        {"pid": 77, "boot_id": BOOT, "updated_at": NOW - 9999}))
    (state / "jobs" / "88.json").write_text("{not json")
    (state / "last.json").write_text(json.dumps({"finished_at": NOW - 900}))
    (state / "last-1001.json").write_text(json.dumps({"finished_at": NOW - 60}))
    (state / "touch-1001.json").write_text(json.dumps({"at": NOW - 30}))
    (state / "touch-0.json").write_text(json.dumps({"at": NOW - 3000}))
    mdir = lane / "verify" / "AgentFlow"
    mdir.mkdir(parents=True)
    (mdir / "main@abc.started.json").write_text(json.dumps(
        {"pid": 90, "at": NOW - 290, "limit_s": 1800.0}))
    (mdir / "old@def.started.json").write_text(json.dumps({"pid": 91, "at": NOW - 290}))
    facts = vm.gather(state, now=NOW, proc=proc, lane_state=lane)
    assert facts["boot_id"] == BOOT and facts["boot_at"] == int(NOW - 7200)
    assert len(facts["jobs"]) == 1 and facts["jobs"][0]["pid_alive"] is True
    assert facts["last"]["finished_at"] == NOW - 60 and facts["touched_at"] == NOW - 30
    live = [m for m in facts["markers"] if m["pid_alive"]]
    assert [m["marker"] for m in live] == ["main@abc.started.json"]
    d = vm.decide(idle_limit_s=LIMIT, **facts)
    assert d.action == "stay" and d.busy and "started marker, pid 90" in d.reason


# ---- the commands ------------------------------------------------------------------------

def test_run_wraps_a_gate_with_a_heartbeat_and_records_the_finish(tmp_path):
    state = tmp_path / "state"
    rc = vm.main(["--state", str(state), "run", "--", sys.executable, "-c",
                  "import sys; sys.exit(3)"])
    assert rc == 3
    assert list((state / "jobs").glob("*.json")) == []
    last = json.loads((state / f"last-{vm._user_key()}.json").read_text())
    assert last["rc"] == 3 and last["finished_at"] > 0


def test_run_removes_its_heartbeat_even_when_the_finish_cannot_be_recorded(tmp_path, monkeypatch):
    state = tmp_path / "state"
    real = vm._write_json

    def flaky(path, data):
        if path.name.startswith("last-"):
            raise OSError("read-only")
        return real(path, data)
    monkeypatch.setattr(vm, "_write_json", flaky)
    assert vm.main(["--state", str(state), "run", "--", sys.executable, "-c", "pass"]) == 0
    assert list((state / "jobs").glob("*.json")) == []


def test_run_without_a_command_is_a_usage_error(tmp_path):
    assert vm.main(["--state", str(tmp_path), "run"]) == 2


def test_touch_writes_a_per_user_file(tmp_path):
    assert vm.main(["--state", str(tmp_path), "touch"]) == 0
    assert json.loads((tmp_path / f"touch-{vm._user_key()}.json").read_text())["at"] > 0


def _fake_gather(monkeypatch, **over):
    facts = {"now": NOW, "boot_id": BOOT, "boot_at": NOW - 86400, "jobs": [], "last": None,
             "touched_at": None, "last_busy_at": None, "busy_since": None,
             "last_progress_at": None, "markers": [], "wrappers": []}
    facts.update(over)
    facts.pop("lane_active", None)
    monkeypatch.setattr(vm, "gather", lambda state, now, lane_state: dict(facts))
    calls, published = [], []
    monkeypatch.setattr(vm, "subprocess", types.SimpleNamespace(
        call=lambda argv: calls.append(argv) or 0))
    monkeypatch.setattr(vm, "publish", lambda record: published.append(record) or True)
    monkeypatch.setattr(vm, "lane_unit_active", lambda: over.get("lane_active", False))
    return calls, published


def test_check_apply_powers_off_only_when_idle_and_publishes(tmp_path, monkeypatch):
    calls, published = _fake_gather(monkeypatch)
    assert vm.main(["--state", str(tmp_path), "check", "--apply"]) == 0
    assert calls == [["systemctl", "poweroff"]]
    watcher = json.loads((tmp_path / "watcher.json").read_text())
    assert watcher["action"] == "shutdown" and published[0]["action"] == "shutdown"
    assert published[0]["checked_at"] == NOW and published[0]["busy"] is False


def test_check_never_powers_off_while_a_gate_runs(tmp_path, monkeypatch):
    calls, published = _fake_gather(monkeypatch, markers=[_marker()])
    assert vm.main(["--state", str(tmp_path), "check", "--apply"]) == 0
    assert calls == []
    watcher = json.loads((tmp_path / "watcher.json").read_text())
    assert watcher["last_busy_at"] == NOW and watcher["busy_since"] == NOW
    assert published[0]["busy"] is True


def test_check_backstop_logs_why(tmp_path, monkeypatch, capsys):
    calls, _ = _fake_gather(monkeypatch, markers=[_marker(at=NOW - 7 * H)],
                            busy_since=NOW - 7 * H)
    assert vm.main(["--state", str(tmp_path), "check", "--apply"]) == 0
    assert calls == [["systemctl", "poweroff"]]
    assert "backstop" in capsys.readouterr().err


def test_check_without_apply_only_reports(tmp_path, monkeypatch, capsys):
    calls, _ = _fake_gather(monkeypatch)
    assert vm.main(["--state", str(tmp_path), "check"]) == 0
    assert calls == [] and "shutdown" in capsys.readouterr().out


def test_publish_puts_to_the_guest_attribute_and_never_raises(monkeypatch):
    seen = {}

    class Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def urlopen(req, timeout):
        seen.update(url=req.full_url, method=req.get_method(),
                    flavor=req.get_header("Metadata-flavor"), body=json.loads(req.data))
        return Resp()
    monkeypatch.setattr(vm.urllib.request, "urlopen", urlopen)
    assert vm.publish({"action": "stay"}) is True
    assert seen["url"].endswith("/instance/guest-attributes/agentflow/idle")
    assert seen["method"] == "PUT" and seen["flavor"] == "Google"
    monkeypatch.setattr(vm.urllib.request, "urlopen",
                        lambda req, timeout: (_ for _ in ()).throw(OSError("no metadata")))
    assert vm.publish({"action": "stay"}) is False


def test_status_json_is_read_only(tmp_path, monkeypatch, capsys):
    calls, published = _fake_gather(monkeypatch, last={"finished_at": NOW - 60})
    assert vm.main(["--state", str(tmp_path), "status", "--json"]) == 0
    data = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert data["action"] == "stay" and data["busy"] is False and data["idle_limit_s"] == LIMIT
    assert calls == [] and published == [] and not (tmp_path / "watcher.json").exists()


def test_the_systemd_units_run_the_hardened_check_on_a_timer():
    service = (UNITS / "agentflow-vm-idle.service").read_text()
    timer = (UNITS / "agentflow-vm-idle.timer").read_text()
    assert "Type=oneshot" in service
    assert "vm_idle_shutdown.py --idle-minutes 20 --backstop-hours 6 check --apply" in service
    for line in ("ProtectSystem=strict", "ReadWritePaths=/var/lib/agentflow-vm",
                 "StateDirectory=agentflow-vm", "StateDirectoryMode=1777",
                 "Environment=AGENTFLOW_VM_STATE=/var/lib/agentflow-vm",
                 "NoNewPrivileges=yes", "PrivateTmp=yes", "TimeoutStartSec=60"):
        assert line in service, line
    assert "OnUnitActiveSec=2min" in timer and "WantedBy=timers.target" in timer
    assert "AccuracySec=5s" in timer and "RandomizedDelaySec=30" in timer
    # vm-stop-if-idle must still trust a decision across the longest gap between checks
    from agentflow_loop import verify_vm
    assert verify_vm.DECISION_FRESH_S >= 120 + 30 + 5 + 10


# ---- review fixes: one boot at a time, recycled heartbeat pids, the shared jobs folder ----

def test_a_recycled_heartbeat_pid_does_not_hold_the_vm():
    job = {"pid": 7, "boot_id": BOOT, "started_at": NOW - 3000, "updated_at": NOW - 2900,
           "pid_alive": True, "pid_started": NOW - 600}          # pid 7 is now someone else
    d = _decide(jobs=[job], boot_at=NOW - 2 * H)
    assert not d.busy and d.action == "shutdown"
    mine = dict(job, pid_started=NOW - 3001)                     # the wrapper itself
    assert _decide(jobs=[mine]).busy


def test_gather_drops_a_previous_boots_busy_spell(tmp_path):
    proc = _proc(tmp_path, {})
    state = tmp_path / "state"
    state.mkdir()
    btime = int(NOW - 7200)
    old = {"busy_since": btime - 50000, "last_progress_at": btime - 40000,
           "last_busy_at": btime - 40000, "boot_id": BOOT}
    (state / "watcher.json").write_text(json.dumps(old))
    facts = vm.gather(state, now=NOW, proc=proc, lane_state=tmp_path / "lane")
    assert facts["busy_since"] is None and facts["last_progress_at"] is None
    (state / "watcher.json").write_text(json.dumps(
        dict(old, busy_since=NOW - 60, last_progress_at=NOW - 60, boot_id="boot-old")))
    facts = vm.gather(state, now=NOW, proc=proc, lane_state=tmp_path / "lane")
    assert facts["busy_since"] is None and facts["last_progress_at"] is None
    (state / "watcher.json").write_text(json.dumps(
        dict(old, busy_since=NOW - 60, last_progress_at=NOW - 30)))
    facts = vm.gather(state, now=NOW, proc=proc, lane_state=tmp_path / "lane")
    assert facts["busy_since"] == NOW - 60 and facts["last_progress_at"] == NOW - 30


def test_check_publishes_its_boot_and_makes_a_shared_jobs_folder(tmp_path, monkeypatch):
    _, published = _fake_gather(monkeypatch, boot_at=NOW - 600)
    jobs = tmp_path / "jobs"
    # Windows stat cannot express the sticky bit, so the contract is asserted on the
    # chmod requests themselves: the watcher must ask for sticky world-writable on a
    # folder it just made, and must never chmod one that already exists. On POSIX the
    # real st_mode is asserted on top, exactly as before.
    chmods = []
    real_chmod = os.chmod

    def spy(path, mode, *a, **kw):
        chmods.append((Path(path), mode))
        return real_chmod(path, mode, *a, **kw)
    monkeypatch.setattr(os, "chmod", spy)
    assert vm.main(["--state", str(tmp_path), "check"]) == 0
    assert published[0]["boot_at"] == NOW - 600 and published[0]["boot_id"] == BOOT
    assert (jobs, 0o1777) in chmods
    if hasattr(os, "getuid"):
        assert jobs.stat().st_mode & 0o7777 == 0o1777
    jobs.chmod(0o755)                                    # an existing folder is left alone
    chmods.clear()
    vm.main(["--state", str(tmp_path), "check"])
    assert all(path != jobs for path, _ in chmods)
    if hasattr(os, "getuid"):
        assert jobs.stat().st_mode & 0o7777 == 0o755


# ---- review 3: stuck markers, the lane unit, far-future files, the marker contract --------

def test_a_live_marker_past_its_own_limit_and_grace_is_stuck():
    limit = 1800.0
    edge = limit + vm.STARTED_GRACE_S + vm.STUCK_MARGIN_S
    before = _marker(at=NOW - edge + 60)
    assert _decide(markers=[before], busy_since=NOW - edge).action == "stay"
    after = _marker(at=NOW - edge - 60)
    d = _decide(markers=[after], busy_since=NOW - edge)
    assert d.action == "shutdown" and d.backstop and "past its own limit" in d.reason
    # a long recipe's marker keeps the VM up until its own limit, but never past 6 h
    long = dict(_marker(at=NOW - 5 * H), limit_s=8 * H)
    assert _decide(markers=[long], busy_since=NOW - 5 * H).action == "stay"
    long = dict(long, at=NOW - 6.1 * H, pid_started=NOW - 6.1 * H - 2,
                proc_started=NOW - 6.1 * H - 2)
    assert _decide(markers=[long], busy_since=NOW - 6.1 * H).action == "shutdown"
    # a stuck marker beside a live wrapper job falls back to the progress backstop
    job = {"pid": 7, "boot_id": BOOT, "updated_at": NOW, "pid_alive": True,
           "started_at": NOW - 600}
    assert _decide(markers=[after], jobs=[job], busy_since=NOW - edge).action == "stay"


def test_check_stays_up_while_the_lane_unit_runs_a_pass(tmp_path, monkeypatch):
    calls, published = _fake_gather(monkeypatch, lane_active=True)
    assert vm.main(["--state", str(tmp_path), "check", "--apply"]) == 0
    assert calls == [] and published[0]["action"] == "stay"
    assert vm.LANE_UNIT in published[0]["reason"]
    # the backstop is not held up by the lane unit (it is active for the whole gate)
    calls, _ = _fake_gather(monkeypatch, lane_active=True,
                            markers=[_marker(at=NOW - 7 * H)], busy_since=NOW - 7 * H)
    assert vm.main(["--state", str(tmp_path), "check", "--apply"]) == 0
    assert calls == [["systemctl", "poweroff"]]


def test_lane_unit_active_reads_systemctl_and_fails_open_to_the_marker_scan():
    def run(state=None, exc=None):
        def go(argv, **kw):
            assert argv == ["systemctl", "is-active", vm.LANE_UNIT]
            assert kw["timeout"] == vm.SYSTEMCTL_TIMEOUT_S
            if exc:
                raise exc
            return types.SimpleNamespace(stdout=state + "\n", returncode=0)
        return go
    assert vm.lane_unit_active(run("active")) and vm.lane_unit_active(run("activating"))
    assert not vm.lane_unit_active(run("inactive"))
    assert not vm.lane_unit_active(run(exc=vm.subprocess.TimeoutExpired("systemctl", 10)))
    assert not vm.lane_unit_active(run(exc=FileNotFoundError("systemctl")))


def test_newest_skips_a_far_future_record(tmp_path):
    (tmp_path / "touch-1.json").write_text(json.dumps({"at": NOW + 10 * H}))
    (tmp_path / "touch-2.json").write_text(json.dumps({"at": NOW - 60}))
    assert vm._newest(tmp_path, "touch", "at", NOW)["at"] == NOW - 60


def test_a_marker_written_by_the_serve_is_read_by_the_watcher(tmp_path, monkeypatch):
    """Contract: the real verify_lane_started.write_started (a slashed branch) and the
    watcher's gather/decide agree on the path and the fields."""
    from agentflow_loop import verify_lane_started
    lane = tmp_path / "lane"
    me = os.getpid()
    proc = _proc(tmp_path, {me: ["python3", "-m", "agentflow", "verify-lane"]},
                 starts={me: NOW - 700})
    monkeypatch.setattr(verify_lane_started, "_own_start", lambda pid: NOW - 700)
    path = verify_lane_started.write_started(lane, "AgentFlow", "claude/some-thread/x",
                                             "c" * 40, limit_s=1800, now=NOW - 600)
    assert path is not None and path.exists()
    facts = vm.gather(tmp_path / "state", now=NOW, proc=proc, lane_state=lane)
    assert len(facts["markers"]) == 1 and facts["markers"][0]["pid_alive"] is True
    d = vm.decide(idle_limit_s=LIMIT, **facts)
    assert d.action == "stay" and d.busy and f"pid {me}" in d.reason
    late = dict(facts, now=NOW + 1800 + vm.STARTED_GRACE_S + vm.STUCK_MARGIN_S)
    assert vm.decide(idle_limit_s=LIMIT, **late).action == "shutdown"


# ---- review 4 (H-1): the lane unit holds an idle shutdown for 15 minutes at most ----------

def _check(tmp_path, monkeypatch, now, **over):
    """One timer check; gather carries `override_since` from the watcher.json the last
    check wrote, as the real gather does."""
    calls, published = _fake_gather(monkeypatch, now=now, **over)
    saved = tmp_path / "watcher.json"
    prior = json.loads(saved.read_text()).get("override_since") if saved.exists() else None
    fake = vm.gather
    monkeypatch.setattr(vm, "gather", lambda state, now, lane_state: dict(
        fake(state, now=now, lane_state=lane_state), override_since=prior))
    assert vm.main(["--state", str(tmp_path), "check", "--apply"]) == 0
    return calls, published[0]


def test_repeated_lane_overrides_end_in_a_shutdown_after_the_limit(tmp_path, monkeypatch,
                                                                   capsys):
    t = NOW
    while t - NOW < vm.LANE_OVERRIDE_MAX_S:
        calls, rec = _check(tmp_path, monkeypatch, t, lane_active=True)
        assert calls == [] and rec["action"] == "stay" and rec["override_since"] == NOW
        t += 150
    calls, rec = _check(tmp_path, monkeypatch, t, lane_active=True)
    assert calls == [["systemctl", "poweroff"]] and rec["action"] == "shutdown"
    assert "lane unit active for >15 min with no started marker" in rec["reason"]
    assert "lane unit active for >15 min" in capsys.readouterr().out


def test_a_check_not_overridden_resets_the_override_spell(tmp_path, monkeypatch):
    _, rec = _check(tmp_path, monkeypatch, NOW, lane_active=True)
    assert rec["override_since"] == NOW
    calls, rec = _check(tmp_path, monkeypatch, NOW + 600, lane_active=False)
    assert calls == [["systemctl", "poweroff"]] and rec["override_since"] is None
    # the next spell starts from scratch, so it holds for another 15 minutes
    calls, rec = _check(tmp_path, monkeypatch, NOW + 1200, lane_active=True)
    assert calls == [] and rec["action"] == "stay" and rec["override_since"] == NOW + 1200
    # a stay for another reason (idle under the limit) clears it too
    _, rec = _check(tmp_path, monkeypatch, NOW + 1300, lane_active=True,
                    last={"finished_at": NOW + 1290})
    assert rec["action"] == "stay" and rec["override_since"] is None


def test_a_live_marker_always_holds_past_any_override_spell(tmp_path, monkeypatch):
    (tmp_path / "watcher.json").write_text(json.dumps({"override_since": NOW - 5 * H}))
    calls, rec = _check(tmp_path, monkeypatch, NOW, lane_active=True, markers=[_marker()])
    assert calls == [] and rec["action"] == "stay" and rec["busy"] is True
    assert rec["override_since"] is None


def test_gather_carries_the_override_spell_within_one_boot_only(tmp_path):
    proc = _proc(tmp_path, {})
    state = tmp_path / "state"
    state.mkdir()
    (state / "watcher.json").write_text(json.dumps({"override_since": NOW - 60}))
    facts = vm.gather(state, now=NOW, proc=proc, lane_state=tmp_path / "lane")
    assert facts["override_since"] == NOW - 60
    (state / "watcher.json").write_text(json.dumps({"override_since": NOW - 60,
                                                    "boot_id": "boot-old"}))
    assert vm.gather(state, now=NOW, proc=proc,
                     lane_state=tmp_path / "lane")["override_since"] is None
