"""agentflow_loop.verify_vm_queue: start the verify VM when cloud verify requests are queued
(Robert, 2026-12-13: "I'm not saying stop to verifying I'm saying don't let it run when it's
not being used"; RULES.md "Idle by default, cheapest first", F-19). A fake ledger and a fake
gcloud; nothing reaches Google Cloud and nothing uses ssh."""

import json
from datetime import timedelta
from types import SimpleNamespace

from agentflow_loop import verify, verify_vm
from agentflow_loop import verify_vm_queue as q

from tests_loop.test_verify_cloud_lane import (
    NOW,
    FakeBranch,
    FakeLedger,
    _req,
    _seams,
    _serve,
)
from tests_loop.test_verify_cloud_lane import _settings as _lane_settings
from tests_loop.test_verify_vm import GCP, FakeGcloud

PEER = "gcp-verify-1"
OLD = "2026-01-01T00:00:00+00:00"           # an hour before NOW


def _settings(tmp_path, **gcp):
    return SimpleNamespace(verify={"cloud": {"repos": ["work"], "peers": [PEER],
                                             "gcp": dict(GCP, **gcp)}},
                           state_dir=tmp_path, name="tower")


def _claim(rid, at, install=PEER):
    return {"type": "claim", "id": rid, "install": install, "at": at}


def _iso(minutes_ago):
    return (NOW - timedelta(minutes=minutes_ago)).isoformat()


def _ensure(tmp_path, records, fake, *, settings=None, now=NOW, ledger=None, **kw):
    lines = []
    ledger = ledger or FakeLedger(records)
    rc = q.ensure_for_queue(settings or _settings(tmp_path), ledger, None, run=fake, now=now,
                            say=lines.append, **kw)
    return rc, lines


def _state(tmp_path):
    return json.loads((tmp_path / "verify-vm" / "ensure.json").read_text())


# ---- when it starts the VM ---------------------------------------------------------------

def test_no_open_cloud_request_never_calls_gcloud(tmp_path):
    fake = FakeGcloud(["TERMINATED"])
    for records in ([], [_req(cloud_ok=False)], [_req(repo="elsewhere", cloud_ok=True)],
                    [_req(cloud_ok=True, tier="scoped")],
                    [_req(cloud_ok=True), _claim("vr-1", OLD)]):
        rc, lines = _ensure(tmp_path, records, fake)
        assert rc == q.OK and "nothing to start" in lines[-1]
    assert fake.calls == []


def test_a_queued_request_starts_a_stopped_vm_once(tmp_path):
    fake = FakeGcloud(["TERMINATED"])
    rc, lines = _ensure(tmp_path, [_req(cloud_ok=True)], fake)
    assert rc == q.OK and "start sent" in lines[-1]
    assert fake.verbs() == ["compute instances describe", "compute instances start"]
    assert fake.calls[1][-1] == "--async"
    assert _state(tmp_path)["started_at"] == NOW.timestamp()


def test_starts_back_off_ten_minutes(tmp_path):
    fake = FakeGcloud(["TERMINATED"])
    _ensure(tmp_path, [_req(cloud_ok=True)], fake)
    rc, lines = _ensure(tmp_path, [_req(cloud_ok=True)], fake, now=NOW + timedelta(minutes=5))
    assert rc == q.OK and "backing off" in lines[-1]
    _ensure(tmp_path, [_req(cloud_ok=True)], fake, now=NOW + timedelta(minutes=11))
    assert fake.verbs().count("compute instances start") == 2


def test_the_remote_stop_flag_skips_without_gcloud(tmp_path):
    fake = FakeGcloud(["TERMINATED"])
    ledger = FakeLedger([_req(cloud_ok=True)], FakeBranch(json.dumps({"stopped": True})))
    rc, lines = _ensure(tmp_path, None, fake, ledger=ledger)
    assert rc == q.OK and "stop flag" in lines[-1] and fake.calls == []


def test_the_budget_guards_label_refuses_the_start(tmp_path):
    fake = FakeGcloud(["TERMINATED"], labels={"cost-guard-stopped": "202601"})
    rc, lines = _ensure(tmp_path, [_req(cloud_ok=True)], fake)
    assert rc == q.REFUSED and "cost-guard-stopped=202601" in lines[-1]
    assert "compute instances start" not in fake.verbs()


def test_refusals_before_any_gcloud_call(tmp_path):
    fake = FakeGcloud(["TERMINATED"])
    no_peers = _settings(tmp_path)
    no_peers.verify["cloud"]["peers"] = []
    assert _ensure(tmp_path, [_req(cloud_ok=True)], fake, settings=no_peers)[0] == q.REFUSED
    game = _settings(tmp_path, instance="bcl-wild-1", allow=["bcl-wild-1"])
    assert _ensure(tmp_path, [_req(cloud_ok=True)], fake, settings=game)[0] == q.REFUSED
    assert q.ensure_for_queue(_settings(tmp_path), None, run=fake,
                              say=lambda s: None) == q.REFUSED
    assert fake.calls == []


def test_a_gcloud_error_is_an_error(tmp_path):
    def run(args, timeout_s):
        return {"rc": 1, "out": "", "err": "permission denied"}
    rc, lines = _ensure(tmp_path, [_req(cloud_ok=True)], run)
    assert rc == q.ERROR and "permission denied" in lines[-1]


# ---- the progress check ------------------------------------------------------------------

def test_running_and_claiming_is_fine(tmp_path):
    start = (NOW - timedelta(minutes=50)).isoformat()
    for extra in ([_req("vr-9", cloud_ok=True), _claim("vr-9", _iso(5))],
                  [_req("vr-9", cloud_ok=True), _claim("vr-9", _iso(45))]):   # in flight
        fake = FakeGcloud(["RUNNING"], last_start=start)
        rc, lines = _ensure(tmp_path, [_req(cloud_ok=True), *extra], fake)
        assert rc == q.OK and "RUNNING" in lines[-1]
    fresh = FakeGcloud(["RUNNING"], last_start=(NOW - timedelta(minutes=10)).isoformat())
    assert _ensure(tmp_path, [_req(cloud_ok=True)], fresh)[0] == q.OK


def test_serve_not_claiming_is_reported_and_blocks_the_next_start(tmp_path):
    start = (NOW - timedelta(minutes=45)).isoformat()
    done = [_req("vr-9", cloud_ok=True), _claim("vr-9", _iso(50)),
            {"type": "result", "id": "vr-9", "install": PEER, "at": _iso(40)}]
    records = [_req(cloud_ok=True), *done]
    rc, lines = _ensure(tmp_path, records, FakeGcloud(["RUNNING"], last_start=start))
    assert rc == q.STALLED and "serve not claiming" in lines[-1]
    assert "held" in _state(tmp_path)
    # the VM idles out; the next check does not start it again
    fake = FakeGcloud(["TERMINATED"])
    rc, lines = _ensure(tmp_path, records, fake, now=NOW + timedelta(minutes=30))
    assert rc == q.STALLED and "not restarting" in lines[-1]
    assert "compute instances start" not in fake.verbs()
    # an overseer's vm-up acknowledges it; the next check may start again
    q.clear_stall(_settings(tmp_path))
    rc, _ = _ensure(tmp_path, records, fake, now=NOW + timedelta(minutes=31))
    assert rc == q.OK and "compute instances start" in fake.verbs()


def test_a_peer_claim_after_the_stall_clears_it(tmp_path):
    start = (NOW - timedelta(minutes=45)).isoformat()
    records = [_req(cloud_ok=True)]
    assert _ensure(tmp_path, records, FakeGcloud(["RUNNING"], last_start=start))[0] == q.STALLED
    later = NOW + timedelta(minutes=20)
    records += [_req("vr-2", cloud_ok=True), _claim("vr-2", later.isoformat())]
    fake = FakeGcloud(["TERMINATED"])
    assert _ensure(tmp_path, records, fake, now=later + timedelta(minutes=1))[0] == q.OK
    assert "stalled" not in _state(tmp_path) and "compute instances start" in fake.verbs()


# ---- the lane pass and the CLI -----------------------------------------------------------

def test_lane_pass_is_throttled_and_logs_only_when_it_acts(tmp_path):
    fake = FakeGcloud(["RUNNING"], last_start=(NOW - timedelta(minutes=5)).isoformat())
    logged = []
    records = [_req(cloud_ok=True)]
    for _ in range(3):
        q.lane_pass(_settings(tmp_path), FakeLedger(records), records, run=fake,
                    log=logged.append, now=NOW)
    assert fake.verbs() == ["compute instances describe"] and logged == []


def test_lane_pass_never_raises(tmp_path):
    def boom(args, timeout_s):
        raise RuntimeError("gcloud vanished")
    logged = []
    q.lane_pass(_settings(tmp_path), FakeLedger([_req(cloud_ok=True)]),
                [_req(cloud_ok=True)], run=boom, log=logged.append, now=NOW)
    assert "RuntimeError" in logged[-1]


def _hook_settings(tmp_path, auto_start, accept_requests=True):
    s = _lane_settings(cloud={"repos": ["work"], "peers": [PEER],
                              "gcp": dict(GCP, auto_start=auto_start)}, lane_repos=["other"])
    s.verify["accept_requests"] = accept_requests
    s.state_dir = tmp_path / "sd"
    return s


def test_the_requester_lane_pass_starts_the_vm_only_with_auto_start(tmp_path):
    for auto, expect in ((False, []), ("yes", []),
                         (True, ["compute instances describe", "compute instances start"])):
        fake = FakeGcloud(["TERMINATED"])
        ledger = FakeLedger([_req(cloud_ok=True)])
        logged = []
        seams = _seams(ledger, logged=logged)
        seams.gcloud = fake
        _serve(tmp_path / str(auto), _hook_settings(tmp_path / str(auto), auto), seams)
        assert fake.verbs() == expect, auto
        if expect:
            assert any("start sent" in ln for ln in logged)
    assert q.auto_start_enabled(_hook_settings(tmp_path, True))
    assert verify  # the lane pass imports it


def test_run_one_runs_the_hook_without_accept_requests_and_while_a_gate_holds_the_lock(
        tmp_path):
    """H1: the hook sits in run_one before try_lock, gated only by auto_start: it runs on an
    install that serves no requests, and while another holder runs a gate."""
    from agentflow_loop import verify_lane
    for accept, locked in ((False, False), (True, True), (False, True)):
        root = tmp_path / f"{accept}-{locked}"
        settings = _hook_settings(root, True, accept_requests=accept)
        fake = FakeGcloud(["TERMINATED"])
        seams = _seams(FakeLedger([_req(cloud_ok=True)]), logged=[])
        seams.gcloud = fake
        sd = root / "sd"
        if locked:
            assert verify_lane.try_lock(sd, "gate-holder")
        try:
            assert verify_lane.run_one(root, sd, "tower", seams=seams,
                                       settings=settings) is None
        finally:
            if locked:
                verify_lane.release_lock(sd, "gate-holder")
        assert fake.verbs() == ["compute instances describe", "compute instances start"], \
            (accept, locked)
        # throttled: the next pass a minute later asks nothing
        seams.now = lambda: NOW + timedelta(minutes=1)
        verify_lane.run_one(root, sd, "tower", seams=seams, settings=settings)
        assert fake.verbs().count("compute instances describe") == 1


def test_cli_routes_vm_ensure_for_queue(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(q, "main", lambda settings, ledger, run: seen.append(ledger) or 3)
    assert verify_vm.main("vm-ensure-for-queue", _settings(tmp_path)) == 3
    assert seen == [None]


# ---- serve not claiming: one boot at a time, from lastStartTimestamp ---------------------

def _at(tmp_path, records, minutes, status, booted=None, **kw):
    """One check at NOW + minutes; `booted` is the instance's lastStartTimestamp, in minutes
    after NOW."""
    last = (NOW + timedelta(minutes=booted)).isoformat() if booted is not None else None
    fake = FakeGcloud([status], last_start=last, **kw)
    rc, lines = _ensure(tmp_path, records, fake, now=NOW + timedelta(minutes=minutes))
    return rc, lines, fake


def test_a_boot_past_its_grace_with_nothing_claimed_stalls_at_once(tmp_path):
    records = [_req(cloud_ok=True)]                         # waiting since an hour before NOW
    assert _at(tmp_path, records, 9, "RUNNING", booted=0)[0] == q.OK      # its chance
    rc, lines, _ = _at(tmp_path, records, 11, "RUNNING", booted=0)
    assert rc == q.STALLED and "serve not claiming" in lines[-1]
    assert "no peer claim since that start" in lines[-1]
    state = _state(tmp_path)
    assert state["held"]["boot"] == NOW.timestamp()
    assert state["failed_boots"] == [NOW.timestamp()]
    rc, lines, fake = _at(tmp_path, records, 25, "TERMINATED", booted=0)
    assert rc == q.STALLED and "not restarting" in lines[-1]
    assert "compute instances start" not in fake.verbs()


def test_signs_of_work_since_the_boot_are_not_a_stall(tmp_path):
    base = [_req(cloud_ok=True)]
    for extra in ([_req("vr-2", cloud_ok=True), _claim("vr-2", _iso(-1))],    # claimed in boot
                  [_req("vr-3", cloud_ok=True), _claim("vr-3", _iso(30))],    # in flight
                  [_req("vr-4", cloud_ok=True), _claim("vr-4", _iso(30)),     # a fresh result
                   {"type": "result", "id": "vr-4", "install": PEER, "at": _iso(-13)}]):
        sub = tmp_path / str(len(extra))
        sub.mkdir(exist_ok=True)
        rc, _, _ = _at(sub, base + extra, 15, "RUNNING", booted=0)
        assert rc == q.OK, extra
    # a request filed after the boot's grace is that boot's to claim later, not a stall
    late = [_req(cloud_ok=True, at=_iso(-11))]
    rc, _, _ = _at(tmp_path / "late", late, 45, "RUNNING", booted=0)
    assert rc == q.OK


def test_two_stopped_boots_without_a_claim_hold_until_the_probe_interval(tmp_path):
    """Boots counted from lastStartTimestamp: a VM the requester never saw RUNNING past its
    grace still counts one failed boot when it is found stopped."""
    records = [_req(cloud_ok=True)]
    rc, _, fake = _at(tmp_path, records, 0, "TERMINATED")             # never started
    assert rc == q.OK and "compute instances start" in fake.verbs()
    rc, _, fake = _at(tmp_path, records, 22, "TERMINATED", booted=1)  # boot 1 ended
    assert rc == q.OK and "compute instances start" in fake.verbs()
    assert _state(tmp_path)["failed_boots"] == [(NOW + timedelta(minutes=1)).timestamp()]
    rc, lines, fake = _at(tmp_path, records, 44, "TERMINATED", booted=23)  # boot 2 ended
    assert rc == q.STALLED and "after 2 boots with no peer claim" in lines[-1]
    assert "compute instances start" not in fake.verbs()
    for m in (46, 120, 44 + 359):
        rc, lines, fake = _at(tmp_path, records, m, "TERMINATED", booted=23)
        assert rc == q.STALLED and "compute instances start" not in fake.verbs()
    # the probe interval passed: one probe start
    rc, lines, fake = _at(tmp_path, records, 44 + 361, "TERMINATED", booted=23)
    assert rc == q.OK and "probe start" in lines[-1]
    assert "compute instances start" in fake.verbs() and "held" not in _state(tmp_path)


def test_a_broken_serve_costs_at_most_two_boots_per_probe_interval(tmp_path):
    records = [_req(cloud_ok=True)]
    boots, m, booted = 0, 0, None
    while m < 6 * 60:                                       # lane checks every 2 minutes
        status = "RUNNING" if booted is not None and m - booted < 22 else "TERMINATED"
        _, _, fake = _at(tmp_path, records, m, status, booted=booted)
        if "compute instances start" in fake.verbs():
            boots += 1
            booted = m + 1
        m += 2
    assert 1 <= boots <= 2


def test_a_failed_async_start_is_not_a_boot_and_requesters_share_one_view(tmp_path):
    records = [_req(cloud_ok=True)]
    rc, lines, _ = _at(tmp_path / "a", records, 0, "TERMINATED", start_rc=1)
    assert rc == q.ERROR and "start failed" in lines[-1]
    assert "failed_boots" not in _state(tmp_path / "a")
    # two requester installs judge the same instance the same way
    for side in ("a", "b"):
        rc, _, _ = _at(tmp_path / side, records, 22, "TERMINATED", booted=1)
        assert rc == q.OK
        assert _state(tmp_path / side)["failed_boots"] == \
            [(NOW + timedelta(minutes=1)).timestamp()]
    # the same lastStartTimestamp seen again is not a second failed boot
    _at(tmp_path / "a", records, 40, "TERMINATED", booted=1)
    assert len(_state(tmp_path / "a")["failed_boots"]) == 1


def test_a_peer_claim_lifts_the_hold_by_the_boot_time_not_the_requesters_clock(tmp_path):
    records = [_req(cloud_ok=True)]
    assert _at(tmp_path, records, 12, "RUNNING", booted=0)[0] == q.STALLED
    # the claim landed 5 minutes into the boot but reached the ledger late: it still lifts
    records += [_req("vr-2", cloud_ok=True), _claim("vr-2", _iso(-5))]
    rc, _, fake = _at(tmp_path, records, 30, "TERMINATED", booted=0)
    assert rc == q.OK and "compute instances start" in fake.verbs()
    state = _state(tmp_path)
    assert "held" not in state and "failed_boots" not in state


def test_vm_up_clears_the_hold_and_the_failed_boots(tmp_path):
    records = [_req(cloud_ok=True)]
    _at(tmp_path, records, 0, "TERMINATED")
    _at(tmp_path, records, 22, "TERMINATED", booted=1)
    _at(tmp_path, records, 44, "TERMINATED", booted=23)
    assert "held" in _state(tmp_path)
    q.clear_stall(_settings(tmp_path))
    assert not {"held", "failed_boots"} & set(_state(tmp_path))
    rc, _, fake = _at(tmp_path, records, 45, "TERMINATED", booted=23)
    # boot 2 is judged again as one failed boot, which alone does not hold
    assert rc == q.OK and "compute instances start" in fake.verbs()


def test_failed_boots_older_than_the_probe_interval_do_not_count(tmp_path):
    records = [_req(cloud_ok=True)]
    _at(tmp_path, records, 22, "TERMINATED", booted=1)
    later = 8 * 60
    fresh = [_req("vr-7", cloud_ok=True, at=_iso(-later + 40))]
    rc, _, fake = _at(tmp_path, fresh, later, "TERMINATED", booted=later - 30)
    assert rc == q.OK and "compute instances start" in fake.verbs()
    assert q.probe_s(_settings(tmp_path, probe_hours=2)) == 2 * 3600
    assert q.probe_s(_settings(tmp_path, probe_hours=0)) == 6 * 3600


def test_a_young_request_does_not_boot_the_vm(tmp_path):
    fake = FakeGcloud(["TERMINATED"])
    young = [_req(cloud_ok=True, at=_iso(3))]
    rc, lines = _ensure(tmp_path, young, fake)
    assert rc == q.OK and "once one has waited 30 min" in lines[-1] and fake.calls == []
    slow = _settings(tmp_path)
    slow.verify["cloud"]["slow_wait_min"] = 2
    assert _ensure(tmp_path, young, fake, settings=slow)[0] == q.OK
    assert "compute instances start" in fake.verbs()
    assert q.slow_wait_s(SimpleNamespace(verify={"cloud": {"slow_wait_min": "x"}})) == 1800


def test_protected_repos_are_not_counted(tmp_path, monkeypatch):
    fake = FakeGcloud(["TERMINATED"])
    guarded = _settings(tmp_path)
    guarded.protected = frozenset({"work"})
    assert "nothing to start" in _ensure(tmp_path, [_req(cloud_ok=True)], fake,
                                         settings=guarded)[1][-1]
    from agentflow_loop import merge_ready
    monkeypatch.setattr(merge_ready, "PROTECTED", frozenset({"work"}))
    assert "nothing to start" in _ensure(tmp_path, [_req(cloud_ok=True)], fake)[1][-1]
    assert fake.calls == []


class CountingBranch(FakeBranch):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.fetches = 0

    def fetch(self):
        self.fetches += 1
        return super().fetch()


def test_the_lane_pass_throttles_before_it_fetches_the_stop_flag(tmp_path):
    branch = CountingBranch(json.dumps({"stopped": True}))
    records = [_req(cloud_ok=True)]
    fake = FakeGcloud(["TERMINATED"])
    for minutes in (0, 1):
        q.lane_pass(_settings(tmp_path), FakeLedger(records, branch), records, run=fake,
                    log=lambda s: None, now=NOW + timedelta(minutes=minutes))
    assert branch.fetches == 1 and fake.calls == []
    young = [_req(cloud_ok=True, at=_iso(-9))]               # 1 min old at NOW+10
    q.lane_pass(_settings(tmp_path), FakeLedger(young, branch), young, run=fake,
                log=lambda s: None, now=NOW + timedelta(minutes=10))
    assert branch.fetches == 1                              # nothing due: no fetch either


def test_the_lane_pass_caps_gcloud_at_thirty_seconds(tmp_path):
    seen = []
    fake = FakeGcloud(["TERMINATED"])

    def run(args, timeout_s):
        seen.append(timeout_s)
        return fake(args, timeout_s)
    q.lane_pass(_settings(tmp_path), FakeLedger([_req(cloud_ok=True)]), [_req(cloud_ok=True)],
                run=run, log=lambda s: None, now=NOW)
    assert seen == [30.0, 30.0] and fake.verbs()[-1] == "compute instances start"


def test_a_standing_refusal_is_logged_once_per_half_hour(tmp_path):
    fake = FakeGcloud(["TERMINATED"], labels={"cost-guard-stopped": "202601"})
    logged = []
    records = [_req(cloud_ok=True)]
    for minutes in range(0, 40, 2):
        q.lane_pass(_settings(tmp_path), FakeLedger(records), records, run=fake,
                    log=logged.append, now=NOW + timedelta(minutes=minutes))
    assert len([ln for ln in logged if "cost-guard-stopped" in ln]) == 2


def test_a_standing_error_is_logged_once_per_half_hour(tmp_path):
    def run(args, timeout_s):
        return {"rc": 1, "out": "", "err": "permission denied"}
    logged = []
    records = [_req(cloud_ok=True)]
    for minutes in range(0, 40, 2):
        q.lane_pass(_settings(tmp_path), FakeLedger(records), records, run=run,
                    log=logged.append, now=NOW + timedelta(minutes=minutes))
    assert len([ln for ln in logged if "permission denied" in ln]) == 2
