"""agentflow_loop.verify_vm: `agentflow verify cloud vm-up|vm-status|vm-stop-if-idle`, the
verify VM on demand (Robert, 2026-12-13 01:03Z/01:04Z; RULES.md "Idle by default, cheapest
first", F-19). Every gcloud call goes to a fake; nothing here reaches Google Cloud."""

import json
import types
from datetime import UTC, datetime

import pytest
from agentflow_loop import verify_lane_cli, verify_vm

GCP = {"project": "proj-a", "zone": "us-central1-a", "instance": "agentflow-verify-1",
       "allow": ["agentflow-verify-1"]}


def _settings(gcp=GCP):
    return types.SimpleNamespace(verify={"cloud": {"gcp": dict(gcp)}} if gcp is not None
                                 else {})


NOW = 1_800_000_000.0


def _guest(decision):
    return json.dumps([{"namespace": "agentflow", "key": "idle",
                        "value": json.dumps(decision)}])


class FakeGcloud:
    """A stand-in for gcloud: a status sequence for `describe`, a guest attribute for the
    watcher's decision. Any other call (ssh above all) fails the test."""

    def __init__(self, statuses, *, watcher=None, labels=None, last_start=None, start_rc=0,
                 stop_rc=0, guest_rc=0):
        self.statuses = list(statuses)
        self.watcher = watcher
        self.labels, self.last_start = labels or {}, last_start
        self.start_rc, self.stop_rc, self.guest_rc = start_rc, stop_rc, guest_rc
        self.calls = []

    def __call__(self, args, timeout_s):
        self.calls.append(list(args))
        verb = args[:3]
        if verb == ["compute", "instances", "describe"]:
            status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
            body = {"status": status, "labels": self.labels}
            if self.last_start:
                body["lastStartTimestamp"] = self.last_start
            return {"rc": 0, "out": json.dumps(body), "err": ""}
        if verb == ["compute", "instances", "start"]:
            return {"rc": self.start_rc, "out": "", "err": "quota" if self.start_rc else ""}
        if verb == ["compute", "instances", "stop"]:
            return {"rc": self.stop_rc, "out": "", "err": ""}
        if verb == ["compute", "instances", "get-guest-attributes"]:
            assert "--query-path=agentflow/" in args
            if self.guest_rc or self.watcher is None:
                return {"rc": 1, "out": "", "err": "not found"}
            return {"rc": 0, "out": _guest(self.watcher), "err": ""}
        raise AssertionError(f"unexpected gcloud call {args}")

    def verbs(self):
        return [" ".join(c[:3]) for c in self.calls]


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def _cfg(**over):
    return verify_vm.load_config(_settings(dict(GCP, **over)))


def _up(fake, cfg=None):
    clock = Clock()
    lines = []
    rc = verify_vm.ensure_up(cfg or _cfg(), fake, sleep=clock.sleep, clock=clock,
                             say=lines.append)
    return rc, lines


# ---- refusals ----------------------------------------------------------------------------

@pytest.mark.parametrize("name, why", [
    ("bcl-wild-1", "never-touch pattern bcl-*"),
    ("old-emberhold-2", "never-touch pattern *emberhold*"),
    ("some-other-vm", "not in [verify.cloud.gcp] allow"),
    ("Bad_Name", "not an instance name"),
])
def test_refused_instances(name, why):
    with pytest.raises(verify_vm.VmConfigError, match="refused") as exc:
        verify_vm.load_config(_settings(dict(GCP, instance=name, allow=[name, "x"]
                                             if "other" not in name else ["x"])))
    assert why in str(exc.value)


def test_the_game_vm_is_refused_even_when_allow_listed_and_built_by_hand():
    with pytest.raises(verify_vm.VmConfigError, match="bcl-"):
        verify_vm.load_config(_settings(dict(GCP, instance="bcl-wild-1", allow=["bcl-wild-1"])))
    with pytest.raises(verify_vm.VmConfigError, match="bcl-"):
        verify_vm.VmConfig("proj-a", "us-central1-a", "bcl-wild-1")


@pytest.mark.parametrize("gcp, why", [
    (None, "no [verify.cloud.gcp]"),
    ({"project": "proj-a", "zone": "us-central1-a"}, "needs instance"),
    (dict(GCP, allow=[]), "default-deny"),
    (dict(GCP, project="Proj A"), "project"),
    (dict(GCP, zone="us central"), "zone"),
])
def test_config_errors(gcp, why):
    with pytest.raises(verify_vm.VmConfigError) as exc:
        verify_vm.load_config(_settings(gcp))
    assert why in str(exc.value)


def test_a_bad_config_never_calls_gcloud(capsys):
    fake = FakeGcloud(["TERMINATED"])
    assert verify_vm.main("vm-up", _settings(dict(GCP, instance="bcl-wild-1")), run=fake) == 2
    assert fake.calls == [] and "refused" in capsys.readouterr().out


# ---- vm-up -------------------------------------------------------------------------------

def test_vm_up_starts_a_stopped_vm_and_waits_for_running_without_ssh():
    fake = FakeGcloud(["TERMINATED", "TERMINATED", "STAGING", "RUNNING"])
    rc, lines = _up(fake)
    assert rc == 0
    assert fake.verbs().count("compute instances start") == 1
    start = fake.calls[1]
    assert start[3:9] == ["agentflow-verify-1", "--project", "proj-a", "--zone",
                          "us-central1-a", "--async"]
    assert all(c[1] == "instances" for c in fake.calls)       # no `compute ssh`
    assert "RUNNING" in lines[-1]


def test_vm_up_on_a_running_vm_does_not_start_it():
    fake = FakeGcloud(["RUNNING"])
    assert _up(fake)[0] == 0
    assert fake.verbs() == ["compute instances describe"]


def test_vm_up_waits_out_a_stop_in_progress_then_starts():
    fake = FakeGcloud(["STOPPING", "STOPPING", "TERMINATED", "RUNNING"])
    assert _up(fake)[0] == 0
    assert fake.verbs().count("compute instances start") == 1


def test_vm_up_restarts_a_vm_that_falls_back_to_terminated():
    # started, then preempted while it waits: TERMINATED for longer than the restart delay
    fake = FakeGcloud(["TERMINATED"] + ["TERMINATED"] * 8 + ["STAGING", "RUNNING"])
    rc, _ = _up(fake)
    assert rc == 0 and fake.verbs().count("compute instances start") == 2


def test_vm_up_gives_up_after_three_starts():
    fake = FakeGcloud(["TERMINATED"])
    rc, lines = _up(fake, _cfg(start_timeout_s=600))
    assert rc == 1 and "after 3 starts" in lines[-1]
    assert fake.verbs().count("compute instances start") == 3


def test_vm_up_times_out_when_the_vm_never_runs():
    fake = FakeGcloud(["TERMINATED", "STAGING"])
    rc, lines = _up(fake, _cfg(start_timeout_s=30))
    assert rc == 1 and "not RUNNING after 30s" in lines[-1]


def test_vm_up_reports_a_failed_start():
    fake = FakeGcloud(["TERMINATED"], start_rc=1)
    rc, lines = _up(fake)
    assert rc == 1 and "start failed: quota" in lines[-1]


def test_vm_up_refuses_a_vm_the_budget_guard_stopped():
    fake = FakeGcloud(["TERMINATED"], labels={"cost-guard-stopped": "202612"})
    rc, lines = _up(fake)
    assert rc == 2 and "cost-guard-stopped=202612" in lines[-1]
    assert "compute instances start" not in fake.verbs()


def test_vm_up_leaves_an_odd_state_alone():
    fake = FakeGcloud(["SUSPENDED"])
    rc, lines = _up(fake)
    assert rc == 1 and "not handled" in lines[-1]
    assert "compute instances start" not in fake.verbs()


def test_vm_up_clears_a_reported_stall(tmp_path, monkeypatch):
    from agentflow_loop import verify_vm_queue
    settings = types.SimpleNamespace(verify={"cloud": {"gcp": dict(GCP)}}, state_dir=tmp_path)
    path = tmp_path / "verify-vm" / "ensure.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"held": {"at": NOW, "boot": NOW - 900, "reason": "x"},
                                "failed_boots": [NOW - 900], "started_at": NOW}))
    monkeypatch.setattr(verify_vm, "ensure_up", lambda cfg, run: 0)
    assert verify_vm.main("vm-up", settings, run=FakeGcloud(["RUNNING"])) == 0
    assert json.loads(path.read_text()) == {"started_at": NOW}
    assert verify_vm_queue  # imported for the state path it owns


# ---- vm-stop-if-idle and vm-status: the guest attribute, never ssh ------------------------

def _stop(fake):
    lines = []
    return verify_vm.stop_if_idle(_cfg(), fake, say=lines.append, now=NOW), lines


def _iso(t):
    return datetime.fromtimestamp(t, UTC).isoformat()


BOOTED = _iso(NOW - 1800)                   # this boot: 30 minutes before NOW
IDLE = {"action": "shutdown", "busy": False, "reason": "no gate for 25.0 min",
        "checked_at": NOW - 60, "boot_at": NOW - 1790}


def test_stop_if_idle_stops_only_when_the_fresh_decision_says_idle():
    fake = FakeGcloud(["RUNNING"], watcher=IDLE, last_start=BOOTED)
    rc, lines = _stop(fake)
    assert rc == 0 and fake.verbs()[-1] == "compute instances stop"
    assert "compute instances get-guest-attributes" in fake.verbs()
    assert "stopped agentflow-verify-1" in lines[-1]
    no_boot = dict(IDLE)
    del no_boot["boot_at"]                  # an older watcher: checked_at alone decides
    assert _stop(FakeGcloud(["RUNNING"], watcher=no_boot, last_start=BOOTED))[0] == 0
    edge = dict(IDLE, checked_at=NOW - verify_vm.DECISION_FRESH_S + 5)
    assert verify_vm.DECISION_FRESH_S == 180   # 2 min + the timer's 30 s jitter + slack
    assert _stop(FakeGcloud(["RUNNING"], watcher=edge, last_start=BOOTED))[0] == 0


@pytest.mark.parametrize("last_start, watcher, why", [
    # a fresh start 30 s ago; the decision (60 s old) is the previous boot's
    (_iso(NOW - 30), IDLE, "before the latest start"),
    (BOOTED, dict(IDLE, boot_at=NOW - 7200), "before the latest start"),
    (None, IDLE, "last start time is unreadable"),
    ("yesterday", IDLE, "last start time is unreadable"),
])
def test_stop_if_idle_never_acts_on_a_previous_boots_decision(last_start, watcher, why):
    fake = FakeGcloud(["RUNNING"], watcher=watcher, last_start=last_start)
    rc, lines = _stop(fake)
    assert rc == 3 and why in lines[-1]
    assert "compute instances stop" not in fake.verbs()


def test_describe_uses_plain_json_and_picks_fields_itself():
    fake = FakeGcloud(["RUNNING"], last_start=BOOTED, labels={"a": "b"})
    info = verify_vm.describe(_cfg(), fake)
    assert fake.calls[0][-1] == "--format=json"
    assert not any("(" in arg for arg in fake.calls[0])     # nothing for cmd.exe to trip on
    assert info == {"status": "RUNNING", "labels": {"a": "b"}, "last_start": BOOTED}
    assert verify_vm.epoch(BOOTED) == NOW - 1800 and verify_vm.epoch("2027-01-15") is None


@pytest.mark.parametrize("watcher", [
    dict(IDLE, action="stay", busy=True, reason="verify gate running (started marker)"),
    dict(IDLE, action="stay", reason="idle 3.0 of 20 min"),
    dict(IDLE, busy=True, reason="backstop: contradiction"),
    dict(IDLE, checked_at=NOW - 3600),             # stale: the watcher stopped publishing
    dict(IDLE, checked_at=NOW - 200),              # older than one 2-minute check (+30 s)
    dict(IDLE, checked_at="soon"),
    None,
])
def test_stop_if_idle_never_stops_a_busy_stale_or_unreadable_vm(watcher):
    fake = FakeGcloud(["RUNNING"], watcher=watcher, last_start=BOOTED)
    rc, _ = _stop(fake)
    assert rc == 3 and "compute instances stop" not in fake.verbs()


def test_stop_if_idle_on_a_stopped_vm_does_nothing():
    fake = FakeGcloud(["TERMINATED"])
    assert _stop(fake)[0] == 0 and fake.verbs() == ["compute instances describe"]


def test_vm_status_shows_the_watcher_and_the_budget_label():
    fake = FakeGcloud(["RUNNING"], last_start="2027-01-15T07:00:00.000-08:00",
                      labels={"cost-guard-stopped": "202701"},
                      watcher=dict(IDLE, action="stay", busy=True,
                                   reason="verify gate running (started marker, pid 9)"))
    text = verify_vm.status_text(_cfg(), fake, now=NOW)
    assert "agentflow-verify-1 (proj-a/us-central1-a): RUNNING" in text
    assert "last start 2027-01-15T07:00" in text and "cost-guard-stopped=202701" in text
    assert "(1 min ago): stay: verify gate running" in text


def test_vm_status_without_a_published_decision():
    text = verify_vm.status_text(_cfg(), FakeGcloud(["TERMINATED"]), now=NOW)
    assert "TERMINATED" in text and "no decision published" in text


def test_describe_errors_are_reported():
    def run(args, timeout_s):
        return {"rc": 1, "out": "", "err": "permission denied"}
    assert verify_vm.instance_status(_cfg(), run) == "ERROR: permission denied"
    assert verify_vm.stop_if_idle(_cfg(), run, say=lambda s: None) == 1
    bad = lambda args, timeout_s: {"rc": 0, "out": "not json", "err": ""}
    assert verify_vm.instance_status(_cfg(), bad).startswith("ERROR")


# ---- run_gcloud: a timeout kills the whole tree (Windows gcloud.cmd holds the pipes) -----

_POPEN: dict = {"made": [], "plan": []}


class _FakePopen:
    """A stand-in for subprocess.Popen: no process is started."""

    def __init__(self, argv, **kw):
        self.argv, self.kw, self.pid, self.returncode = argv, kw, 4321, 0
        self.waits, self.plan = [], list(_POPEN["plan"])
        _POPEN["made"].append(self)

    def communicate(self, timeout=None):
        self.waits.append(timeout)
        step = self.plan.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step


def _popen(monkeypatch, plan):
    _POPEN["made"], _POPEN["plan"] = [], plan
    killed = []
    monkeypatch.setattr(verify_vm.subprocess, "Popen", _FakePopen)
    monkeypatch.setattr(verify_vm.procs, "_kill_tree", killed.append)
    return killed


def test_run_gcloud_keeps_stdout_apart_and_starts_hidden(monkeypatch):
    killed = _popen(monkeypatch, [('[{"status": "RUNNING"}]', "a warning\n")])
    out = verify_vm.run_gcloud(["compute", "instances", "list"], 5)
    assert out == {"rc": 0, "out": '[{"status": "RUNNING"}]', "err": "a warning\n"}
    p = _POPEN["made"][0]
    assert p.argv[1:] == ["compute", "instances", "list"] and p.waits == [5]
    assert p.kw["stdout"] is verify_vm.subprocess.PIPE
    assert p.kw["stderr"] is verify_vm.subprocess.PIPE      # not merged into stdout
    assert p.kw["stdin"] is verify_vm.subprocess.DEVNULL and "creationflags" in p.kw
    assert p.kw["env"]["CLOUDSDK_CORE_DISABLE_PROMPTS"] == "1" and killed == []


def test_run_gcloud_timeout_kills_the_tree_and_never_hangs_on_the_pipes(monkeypatch):
    late = verify_vm.subprocess.TimeoutExpired("gcloud", 5)
    killed = _popen(monkeypatch, [late, late])             # the drain times out too
    out = verify_vm.run_gcloud(["compute", "instances", "describe"], 5)
    p = _POPEN["made"][0]
    assert killed == [p] and p.waits == [5, verify_vm.procs._DRAIN_TIMEOUT_S]
    assert out["rc"] == -1 and "timed out after 5s; process tree killed" in out["err"]
    killed = _popen(monkeypatch, [late, ("partial", "")])
    assert verify_vm.run_gcloud(["x"], 5)["rc"] == -1 and len(killed) == 1


def test_run_gcloud_reports_a_missing_binary(monkeypatch):
    def boom(argv, **kw):
        raise FileNotFoundError("gcloud")
    monkeypatch.setattr(verify_vm.subprocess, "Popen", boom)
    out = verify_vm.run_gcloud(["x"], 5)
    assert out["rc"] == -1 and "FileNotFoundError" in out["err"]


# ---- the CLI wiring ----------------------------------------------------------------------

def test_cli_routes_vm_actions(monkeypatch):
    seen = []
    monkeypatch.setattr(verify_vm, "main", lambda action, settings: seen.append(action) or 0)
    monkeypatch.setattr("agentflow_loop.config.load", lambda path=None: _settings())
    for action in verify_vm.ACTIONS:
        args = types.SimpleNamespace(extra=[action], config=None)
        assert verify_lane_cli.cloud_main(args) == 0
    assert seen == list(verify_vm.ACTIONS)


def test_cli_usage_names_the_vm_actions(capsys):
    assert verify_lane_cli.cloud_main(types.SimpleNamespace(extra=["vm-bogus"])) == 2
    assert "vm-up|vm-status|vm-stop-if-idle|vm-ensure-for-queue" in capsys.readouterr().out
