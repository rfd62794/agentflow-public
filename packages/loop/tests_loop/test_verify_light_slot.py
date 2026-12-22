"""verify_light_slot: the default-off second verify slot. Every probe, clock,
pid check, ledger and request runner is a fake; the OS file locks are real
(tmp_path) so exclusion is the production primitive."""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from agentflow_loop import heavy_lease, heavy_test_slot, verify_light_slot as vls
from agentflow_loop.verify_lane import _LaneLock

NOW = 1_000_000.0
HOLDER = "lane-x"


class FakeLedger:
    def __init__(self, records, claim_ok=True):
        self.records, self.claim_ok, self.claimed = list(records), claim_ok, []

    def read(self):
        return list(self.records)

    def claim(self, rid, install):
        self.claimed.append(rid)
        return self.claim_ok


def _req(rid="r1", tier="docs", repo="Repo"):
    return {"type": "request", "id": rid, "repo": repo, "branch": "b",
            "sha": "a" * 40, "tier": tier,
            "requested_at": datetime.now(timezone.utc).isoformat()}


def _settings(tmp_path, light=1, **verify):
    v = {"accept_requests": True, "light_slots": light, **verify}
    return SimpleNamespace(state_dir=tmp_path, verify=v, harness=None,
                           limits=SimpleNamespace(min_free_ram_gb=4.0),
                           log_file=None)


def _heavy(tmp_path, *, pid=99999, since=NOW - 1000, kind="verify"):
    assert heavy_lease.acquire(tmp_path, "verify:h:1:abc", kind, pid, since,
                               lambda p: True, 7200)


class Run:
    """The request runner fake; records the heavy-slot depth it ran under."""
    def __init__(self):
        self.calls, self.depth = [], None

    def __call__(self, root, holder, settings, seams, ledger, req, state_dir=None):
        self.calls.append(req["id"])
        self.depth = getattr(heavy_test_slot._depth, "n", 0)
        return {"outcome": "pass", "id": req["id"]}


def _go(tmp_path, settings=None, records=None, *, free=9.0, cpu=10.0, alive=True,
        run=None, ledger=None):
    run = run if run is not None else Run()
    log = []
    got = vls.serve_beside(
        tmp_path, tmp_path, HOLDER, seams=SimpleNamespace(log=log.append),
        settings=settings or _settings(tmp_path), now=NOW,
        free_ram=free if callable(free) else (lambda: free),
        cpu_pct=cpu if callable(cpu) else (lambda: cpu),
        pid_alive=lambda p: alive,
        ledger=ledger or FakeLedger(records if records is not None else [_req()]),
        run_request=run)
    return got, run, log


def _lock_free(tmp_path):
    lock = _LaneLock(tmp_path, name=vls.LOCK_NAME)
    ok = lock.try_acquire()
    lock.release()
    return ok


# --- config ---------------------------------------------------------------

@pytest.mark.parametrize("raw,want", [(None, 0), (0, 0), (1, 1), (5, 1),
                                      (-2, 0), ("x", 0), (True, 1)])
def test_light_slots_clamp(raw, want):
    s = SimpleNamespace(verify={} if raw is None else {"light_slots": raw})
    assert vls.config_of(s)[0] == want


def test_config_defaults_and_bad_values():
    assert vls.config_of(SimpleNamespace(verify=None)) == (0, 0.0, 85.0, 1.0)
    s = SimpleNamespace(verify={"light_ram_margin_gb": -3, "light_max_cpu_pct": "z",
                                "light_heavy_reserve_frac": 9})
    assert vls.config_of(s) == (0, 0.0, 85.0, 1.0)


# --- default off: byte-identical -------------------------------------------

def test_default_off_touches_nothing(tmp_path):
    _heavy(tmp_path)
    for s in (_settings(tmp_path, light=0), SimpleNamespace(state_dir=tmp_path,
                                                            verify={})):
        got, run, log = _go(tmp_path, settings=s)
        assert got is None and run.calls == [] and log == []
    assert not (tmp_path / vls.LOCK_NAME).exists()


def test_off_without_accept_requests(tmp_path):
    _heavy(tmp_path)
    got, run, _ = _go(tmp_path, settings=_settings(tmp_path, accept_requests=False))
    assert got is None and run.calls == []


# --- admission --------------------------------------------------------------

def test_admits_one_light_beside_a_held_heavy(tmp_path):
    _heavy(tmp_path)
    got, run, log = _go(tmp_path, free=9.0)          # floor 4 + heavy 3 + need 2
    assert got == {"outcome": "pass", "id": "r1"} and run.calls == ["r1"]
    assert run.depth == 1                            # bypassed the heavy slot
    assert getattr(heavy_test_slot._depth, "n", 0) == 0
    assert _lock_free(tmp_path)                      # its own slot released
    assert any("admitted r1" in line for line in log)


def test_light_run_does_not_queue_behind_the_heavy_slot(tmp_path):
    _heavy(tmp_path)
    held = _LaneLock(tmp_path, name=heavy_test_slot.slot_path(tmp_path).name)
    assert held.try_acquire()                        # the heavy suite's pytest slot

    class InSlot(Run):
        def __call__(self, *a, **k):
            with heavy_test_slot.slot("light", state_dir=tmp_path,
                                      settings=_settings(tmp_path), timeout_s=0,
                                      sleep=lambda s: None):
                return super().__call__(*a, **k)
    try:
        got, run, _ = _go(tmp_path, run=InSlot())
    finally:
        held.release()
    assert got is not None                           # no HeavySlotTimeout


@pytest.mark.parametrize("free,ok", [(8.99, False), (9.0, True), (0.0, False)])
def test_ram_margin_boundary(tmp_path, free, ok):
    _heavy(tmp_path)
    got, run, _ = _go(tmp_path, free=free)
    assert (got is not None) is ok


def test_margin_setting_raises_the_bar(tmp_path):
    _heavy(tmp_path)
    s = _settings(tmp_path, light_ram_margin_gb=1.5)
    assert _go(tmp_path, settings=s, free=10.4)[0] is None
    assert _go(tmp_path, settings=s, free=10.5)[0] is not None


def test_heavy_reserve_uses_the_measured_full_footprint(tmp_path):
    _heavy(tmp_path)
    res = {"type": "result", "id": "z", "repo": "Repo", "tier": "full",
           "install": HOLDER, "used_ram_gb": 6.0}
    recs = [res, _req()]
    assert _go(tmp_path, records=recs, free=11.9)[0] is None    # 4 + 6 + 2
    assert _go(tmp_path, records=recs, free=12.0)[0] is not None


def test_governor_floor_is_respected(tmp_path):
    _heavy(tmp_path)
    gov = {"governor": {"min_free_ram_mb": 8192}}                # kill floor 8 GB
    s = _settings(tmp_path, **gov)
    assert _go(tmp_path, settings=s, free=12.9)[0] is None      # 8 + 3 + 2 = 13
    assert _go(tmp_path, settings=s, free=13.0)[0] is not None
    assert vls.floor_gb(s) >= 8.0


def test_floor_never_below_the_heavy_start_and_mode_floor(tmp_path):
    s = _settings(tmp_path)
    assert vls.floor_gb(s) == 4.0
    s.harness = {"heavy_min_free_ram_gb": 6.0}
    assert vls.floor_gb(s) == 6.0
    s.harness = None
    s.limits.min_free_ram_gb = 7.0
    assert vls.floor_gb(s) == 7.0


@pytest.mark.parametrize("cpu,ok", [(85.0, True), (86.0, False), (None, False)])
def test_cpu_ceiling(tmp_path, cpu, ok):
    _heavy(tmp_path)

    def probe():
        if cpu is None:
            raise OSError("no counter")
        return cpu
    assert (_go(tmp_path, cpu=probe)[0] is not None) is ok


def test_cpu_ceiling_stays_under_the_governor_hot_line(tmp_path):
    _heavy(tmp_path)
    s = _settings(tmp_path, governor={"hot_cpu_pct": 70.0})
    assert _go(tmp_path, settings=s, cpu=69.0)[0] is not None
    assert _go(tmp_path, settings=s, cpu=70.0)[0] is None


def test_free_ram_probe_failures_deny(tmp_path):
    _heavy(tmp_path)

    def boom():
        raise OSError("sysconf")
    assert _go(tmp_path, free=boom)[0] is None
    assert _go(tmp_path, free=0)[0] is None                      # failed Windows call
    assert _go(tmp_path, free=float("nan"))[0] is None
    assert _go(tmp_path, cpu=float("nan"))[0] is None


# --- the heavy lease --------------------------------------------------------

def test_no_heavy_lease_denies(tmp_path):
    got, run, log = _go(tmp_path)
    assert got is None and run.calls == []
    assert any("no live heavy lease" in line for line in log)


def test_dead_heavy_pid_denies(tmp_path):
    _heavy(tmp_path)
    assert _go(tmp_path, alive=False)[0] is None


def test_stale_heavy_lease_denies(tmp_path):
    _heavy(tmp_path, since=NOW - 8000)                           # past the 2 h ttl
    assert _go(tmp_path)[0] is None


def test_cold_heavy_start_denies(tmp_path):
    _heavy(tmp_path, since=NOW - 30)                             # inside warm_s
    assert _go(tmp_path)[0] is None


def test_own_pid_lease_denies(tmp_path):
    import os
    _heavy(tmp_path, pid=os.getpid())
    assert _go(tmp_path)[0] is None


def test_devin_settling_denies(tmp_path):
    _heavy(tmp_path)
    assert heavy_lease.acquire(tmp_path, "devin:d:2:x", "devin", 5, NOW - 10,
                               lambda p: True, 7200, settle_s=90, warm_s=120)
    got, _, log = _go(tmp_path)
    assert got is None and any("Devin" in line for line in log)


def test_unreadable_lease_state_denies(tmp_path):
    (tmp_path / heavy_lease.FILE_NAME).write_text("{not json", encoding="utf-8")
    assert _go(tmp_path)[0] is None


# --- which requests are light ------------------------------------------------

@pytest.mark.parametrize("tier,measured,ok", [
    ("full", None, False), ("full", 1.0, False), (None, None, False),
    ("weird", None, False), ("patch", None, False), ("feature", None, False),
    ("docs", None, True), ("skip", None, True), ("scaffold", None, False),
    ("targeted", None, False), ("targeted", 2.4, True), ("targeted", 3.0, False),
    ("test-only", 1.0, True), ("test-only", None, False)])
def test_which_tiers_are_light(tmp_path, tier, measured, ok):
    _heavy(tmp_path)
    req = _req(tier=tier or "full")
    if tier is None:
        del req["tier"]
    recs = [req]
    if measured:
        recs.insert(0, {"type": "result", "id": "m", "repo": "Repo", "tier": tier,
                        "install": HOLDER, "used_ram_gb": measured})
    got, run, _ = _go(tmp_path, records=recs, free=50.0)
    assert (run.calls == ["r1"]) is ok


def test_peer_measurement_never_sizes_a_light(tmp_path):
    _heavy(tmp_path)
    recs = [{"type": "result", "id": "m", "repo": "Repo", "tier": "targeted",
             "install": "other", "used_ram_gb": 1.0}, _req(tier="targeted")]
    assert _go(tmp_path, records=recs, free=50.0)[1].calls == []


def test_a_claimed_or_lost_race_runs_nothing(tmp_path):
    _heavy(tmp_path)
    led = FakeLedger([_req()], claim_ok=False)
    got, run, _ = _go(tmp_path, ledger=led)
    assert got is None and led.claimed == ["r1"] and run.calls == []
    assert _lock_free(tmp_path)


# --- one light only, own lease only -----------------------------------------

def test_second_light_is_denied_and_the_holder_keeps_its_lock(tmp_path):
    _heavy(tmp_path)
    first = _LaneLock(tmp_path, name=vls.LOCK_NAME)
    assert first.try_acquire()
    try:
        got, run, log = _go(tmp_path)
        assert got is None and run.calls == []
        assert any("light slot full" in line for line in log)
        assert not _lock_free(tmp_path)               # the other's lock untouched
    finally:
        first.release()
    assert _lock_free(tmp_path)


def test_a_failing_run_still_releases_its_own_slot(tmp_path):
    _heavy(tmp_path)

    def boom(*a, **k):
        raise RuntimeError("suite blew up")
    got, _, log = _go(tmp_path, run=boom)
    assert got is None and _lock_free(tmp_path)
    assert getattr(heavy_test_slot._depth, "n", 0) == 0


# --- pure decision table -----------------------------------------------------

BASE = dict(slots=1, light_held=False, heavy_ok=True, heavy_why="", free_gb=9.0,
            floor_gb=4.0, heavy_reserve_gb=3.0, need_gb=2.0, margin_gb=0.0,
            cpu_pct=10.0, max_cpu_pct=85.0)


@pytest.mark.parametrize("over,ok,why", [
    ({}, True, ""),
    ({"slots": 0}, False, "light slots off"),
    ({"light_held": True}, False, "light slot full"),
    ({"heavy_ok": False, "heavy_why": "nope"}, False, "nope"),
    ({"free_gb": None}, False, "free RAM unmeasurable"),
    ({"free_gb": 8.9}, False, "light needs"),
    ({"need_gb": 0.5, "free_gb": 8.9}, False, "light needs"),   # clamped up to 2.0
    ({"floor_gb": 6.0}, False, "light needs"),
    ({"cpu_pct": None}, False, "CPU unmeasurable"),
    ({"cpu_pct": 90.0}, False, "CPU 90%"),
])
def test_decide_table(over, ok, why):
    got, reason = vls.decide(**{**BASE, **over})
    assert got is ok and reason.startswith(why)


# --- the run_one hook -----------------------------------------------------------

def test_run_one_calls_the_hook_only_when_the_lane_lock_is_not_ours(tmp_path, monkeypatch):
    from agentflow_loop import verify_lane
    seen = []
    monkeypatch.setattr(vls, "serve_beside",
                        lambda *a, **k: seen.append((a, k)) or "served")
    monkeypatch.setattr(verify_lane.verify_lane_started, "sweep_overdue",
                        lambda *a, **k: None)
    monkeypatch.setattr(verify_lane, "try_lock", lambda *a, **k: False)
    got = verify_lane.run_one(tmp_path, tmp_path, HOLDER, seams=SimpleNamespace(),
                              settings=None)
    assert got == "served" and seen[0][0] == (tmp_path, tmp_path, HOLDER)
