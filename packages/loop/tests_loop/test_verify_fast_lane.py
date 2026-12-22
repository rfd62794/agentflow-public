"""verify_fast_lane (Verify_Lane_Width P2, shipped usable with P1): a docs
request is served with no heavy lease and no heavy slot, behind the brakes on
main; disabled, a heavy worker serves docs requests exactly as before."""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from agentflow_loop import (hardware_profile, heavy_gate, heavy_test_slot,
                            lane_spawn, verify, verify_fast_lane, verify_lane,
                            verify_router)

SHA = "d" * 40
DIRECTIVE = ("docs/directives/D.md\n", "4\t2\tdocs/directives/D.md\n")


@pytest.fixture(autouse=True)
def _fresh_cache():
    verify_router._CACHE.clear()
    yield
    verify_router._CACHE.clear()


class FakeLedger:
    def __init__(self, records=()):
        self.records = [dict(r) for r in records]

    def read(self):
        return list(self.records)

    def append(self, rec, message=""):
        self.records.append(dict(rec))

    def claim(self, rid, install):
        if verify_lane._claimable(verify_lane._fold(self.records).get(rid)):
            self.records.append({"type": "claim", "id": rid, "install": install})
            return True
        return False

    def mark_unclaimed(self, rid, install):
        return False


def _git(repo, *a, **k):
    if a[:2] == ("diff", "--name-only"):
        return 0, DIRECTIVE[0]
    if a[:2] == ("diff", "--numstat"):
        return 0, DIRECTIVE[1]
    if a[:3] == ("rev-parse", "--verify", "-q"):
        return 0, SHA
    if a[:2] == ("merge-base", "--is-ancestor"):
        return 1, ""
    return 0, ""


def _req():
    return {"type": "request", "id": "vr-f", "repo": "work", "branch": "feat",
            "sha": SHA, "requester": "devin",
            "requested_at": "2026-01-01T00:00:00+00:00", "min_free_ram_gb": 2.0,
            "base": "main", "tier": "docs", "tier_mode": "docs"}


def _settings(tmp_path, enabled=True):
    return SimpleNamespace(
        state_dir=tmp_path / "sd", name="tower",
        verify={"accept_requests": True, "fast_lane": {"enabled": enabled}},
        limits=SimpleNamespace(min_free_ram_gb=4.0),
        hardware={"device_class": "desktop"})


def _probes(cls="desktop", thermal=(50.0,), line="ac", game=(False, ""),
            mode="normal"):
    prof = hardware_profile.resolve(SimpleNamespace(hardware={"device_class": cls}))
    return SimpleNamespace(profile=lambda: prof, thermal=lambda: list(thermal or []) or None,
                           power_line=lambda: line, game=lambda: game,
                           mode=lambda: mode)


def _seams(ledger, ran, rep):
    def fake_verify(repo_root, br, base, suite=None, tier="full", expected_sha=None):
        ran.append(tier)
        return rep
    return SimpleNamespace(
        scan=lambda root: [], git=_git, ledger=ledger, free_ram=lambda: 20.0,
        mail=lambda *a: None, render=verify.render, verify=fake_verify,
        log=lambda line: None, probes=_probes(),
        now=lambda: datetime(2026, 1, 1, 1, 0, tzinfo=timezone.utc))


def test_a_docs_request_is_served_while_heavy_holds_every_slot_and_the_lease(
        tmp_path, monkeypatch):
    sd = tmp_path / "sd"
    settings = _settings(tmp_path)
    held = [verify_lane._LaneLock(sd, name=heavy_test_slot.slot_path(sd, i).name)
            for i in range(3)]
    assert all(lock.try_acquire() for lock in held)

    def no_heavy(*a, **k):
        raise AssertionError("the fast lane must never take the heavy lease/slot")
    monkeypatch.setattr(heavy_gate, "admit", no_heavy)
    monkeypatch.setattr(heavy_test_slot, "slot", no_heavy)
    ran, ledger = [], FakeLedger([_req()])
    rep = verify.Report(branch="feat", head=SHA, safe=True)
    rep.suite_seconds = 4.0
    out = verify_fast_lane.run_fast(tmp_path, sd, "tower", settings=settings,
                                    seams=_seams(ledger, ran, rep))
    for lock in held:
        lock.release()
    assert ran == ["docs"] and out["tier"] == "docs"
    result = [r for r in ledger.records if r["type"] == "result"][0]
    assert "cold_s" in result and result["cold_s"] >= 0


def test_the_fast_suite_seam_takes_a_fast_slot_never_a_heavy_one(tmp_path):
    sd = tmp_path / "sd"
    settings = _settings(tmp_path)
    heavy = verify_lane._LaneLock(sd, name=heavy_test_slot.slot_path(sd, 0).name)
    assert heavy.try_acquire()
    seen = []
    run = verify_fast_lane.guarded(lambda c, cwd, t: (seen.append(
        sorted(p.name for p in sd.iterdir() if p.name.startswith("agentflow-fast"))),
        (0, "ok"))[1], verb="t", settings=settings, state_dir=sd)
    assert run("x", ".", 5) == (0, "ok")
    heavy.release()
    assert seen and "agentflow-fast-test.lock" in seen[0]
    assert verify_fast_lane.is_fast_tier("docs", settings)
    assert not verify_fast_lane.is_fast_tier("full", settings)
    assert not verify_fast_lane.is_fast_tier("docs", _settings(tmp_path, False))


def test_disabled_a_heavy_worker_serves_docs_requests_exactly_as_before(tmp_path):
    settings = _settings(tmp_path, enabled=False)
    ran, ledger = [], FakeLedger([_req()])
    rep = verify.Report(branch="feat", head=SHA, safe=True)
    assert verify_fast_lane.run_fast(tmp_path, tmp_path / "sd", "tower",
                                     settings=settings,
                                     seams=_seams(ledger, ran, rep)) is None
    verify_lane.run_one(tmp_path, tmp_path / "sd", "tower",
                        seams=_seams(ledger, ran, rep), settings=settings)
    assert ran == ["docs"]


def test_enabled_a_heavy_worker_leaves_a_fast_request_open(tmp_path):
    settings = _settings(tmp_path)
    ran, ledger = [], FakeLedger([_req()])
    rep = verify.Report(branch="feat", head=SHA, safe=True)
    verify_lane.run_one(tmp_path, tmp_path / "sd", "tower",
                        seams=_seams(ledger, ran, rep), settings=settings)
    assert ran == [] and not [r for r in ledger.records if r["type"] == "claim"]


def test_accept_requests_off_keeps_the_fast_lane_and_its_spawn_closed(tmp_path):
    """The fast lane serves the shared request ledger, so the ledger's own
    accept_requests gate applies to it exactly as it does to the heavy lane."""
    settings = _settings(tmp_path)
    settings.verify["accept_requests"] = False
    ran, ledger = [], FakeLedger([_req()])
    rep = verify.Report(branch="feat", head=SHA, safe=True)
    assert verify_fast_lane.run_fast(tmp_path, tmp_path / "sd", "tower",
                                     settings=settings,
                                     seams=_seams(ledger, ran, rep)) is None
    assert ran == [] and not [r for r in ledger.records if r["type"] == "claim"]
    assert not lane_spawn.spawn_fast(settings, spawn_fn=lambda args: None,
                                     probe=lambda: True)


@pytest.mark.parametrize("probes,why", [
    (_probes(thermal=(86.0,)), "thermal"),
    (_probes(cls="laptop", thermal=()), "thermal"),
    (_probes(cls="laptop", line="battery"), "battery"),
    (_probes(game=(True, "fullscreen")), "interactive"),
    (_probes(mode="gaming"), "interactive"),
])
def test_each_brake_holds_the_lane(tmp_path, probes, why):
    lines = []
    settings = _settings(tmp_path)
    assert not verify_fast_lane.fast_lane_enabled(
        settings, log=lines.append, free_ram=lambda: 20.0, probes=probes)
    assert any(f"held - {why}" in line for line in lines)


def test_ram_brakes_and_clear_and_dark_by_default(tmp_path):
    settings = _settings(tmp_path)
    assert verify_fast_lane.fast_lane_enabled(settings, free_ram=lambda: 20.0,
                                              probes=_probes())
    assert verify_fast_lane.brake(settings, free_ram=lambda: 1.0,
                                  probes=_probes()).startswith("ram")
    assert verify_fast_lane.brake(settings, free_ram=lambda: 5.0,
                                  probes=_probes()).startswith("ram")
    assert not verify_fast_lane.fast_lane_enabled(_settings(tmp_path, False))
    assert verify_fast_lane.config_of(SimpleNamespace(
        verify={"fast_lane": {"enabled": "yes", "slots": "x"}})) == \
        {"enabled": False, "slots": 2, "max_workers": 2, "warm_clone": False}


def test_spawn_fast_only_when_enabled_and_its_lock_is_free(tmp_path):
    spawned = []
    assert not lane_spawn.spawn_fast(_settings(tmp_path, False),
                                     spawn_fn=spawned.append, probe=lambda: True)
    assert not lane_spawn.spawn_fast(_settings(tmp_path), spawn_fn=spawned.append,
                                     probe=lambda: False)
    assert lane_spawn.spawn_fast(_settings(tmp_path), spawn_fn=spawned.append,
                                 probe=lambda: True)
    assert spawned == [("verify-lane", "--fast")]


def test_cold_fields():
    rep = SimpleNamespace(suite_seconds=10.0)
    assert verify_fast_lane.cold_fields(rep, 75.5) == {"cold_s": 65.5}
    assert verify_fast_lane.cold_fields(SimpleNamespace(), 5.0) == {}
