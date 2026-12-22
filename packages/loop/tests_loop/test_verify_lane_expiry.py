"""verify_lane_expiry: the request TTL - a real age ceiling across claims and
requeues. The 2026-11-15/16 gap: request_timeout only expired UNCLAIMED
requests and a requeue stamped a fresh requested_at, so work filed on
2026-11-04 was still served twelve days later. `request_ttl` (default 3d)
is measured from the request's ORIGINAL filing time (origin_at) and binds
open requests and this install's own claims alike: a stale request is
closed `expired: stale request`, never run, never requeued.

Fakes mirror test_verify_lane's request-serving setup: no real suite runs.
"""

import os
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import verify, verify_lane
from agentflow_loop import verify_lane_expiry as ve


@pytest.fixture(autouse=True)
def _release_held_lane_locks(monkeypatch):
    """Same lane-lock guard as test_verify_lane: a real QueueLock under the
    tmp state dir, private name per xdist worker, released after each test."""
    monkeypatch.setattr(
        verify_lane, "LOCK_NAME",
        f"agentflow-verify-lane-test-expiry-{os.getpid()}.lock")
    yield
    for holder in list(verify_lane._LOCKS):
        verify_lane._LOCKS.pop(holder).release()


class FakeLedger:
    def __init__(self, records=()):
        self.records = [dict(r) for r in records]

    def read(self):
        return list(self.records)

    def append(self, rec, message=""):
        self.records.append(dict(rec))

    def claim(self, rid, install):
        if verify_lane._claimable(verify_lane._fold(self.records).get(rid)):
            self.records.append({"type": "claim", "id": rid, "install": install,
                                 "at": "2026-01-01T00:00:00+00:00"})
            return True
        return False

    def mark_unclaimed(self, rid, install):
        if verify_lane._claimable(verify_lane._fold(self.records).get(rid)):
            self.records.append({"type": "unclaimed", "id": rid, "install": install,
                                 "at": "2026-01-01T00:00:00+00:00"})
            return True
        return False


def _req(rid="vr-1", repo="work", branch="feat", sha="a" * 40, *,
         requester="devin", at="2026-01-01T00:00:00+00:00", ram_gb=6.0, **extra):
    rec = {"type": "request", "id": rid, "repo": repo, "branch": branch,
           "sha": sha, "requester": requester, "requested_at": at,
           "min_free_ram_gb": ram_gb, "base": "main"}
    rec.update(extra)
    return rec


def _settings(accept=True, min_ram=4.0, ttl=None, verify_lane_cfg=None):
    cfg = {"accept_requests": accept}
    if ttl is not None:
        cfg["request_ttl"] = ttl
    s = SimpleNamespace(verify=cfg,
                        limits=SimpleNamespace(min_free_ram_gb=min_ram))
    if verify_lane_cfg is not None:
        s.verify_lane = verify_lane_cfg
    return s


def _seams(ledger, *, free_ram=20.0, verify_fn=None, sent=None, git_fn=None,
           now=None):
    sent = sent if sent is not None else []
    return SimpleNamespace(
        scan=lambda root: [],
        git=git_fn or (lambda repo, *a, **k: (0, "")),
        ledger=ledger,
        free_ram=lambda: free_ram,
        mail=lambda to, kind, text: sent.append((to, kind, text)),
        render=verify.render,
        now=now or (lambda: datetime(2026, 1, 5, 0, 0, tzinfo=timezone.utc)),
        verify=verify_fn or (lambda *a, **k:
                             pytest.fail("no request should have run")))


# ---- request_ttl_s: config parsing -------------------------------------------


def test_request_ttl_defaults_to_three_days():
    for s in (SimpleNamespace(), SimpleNamespace(verify={}), None):
        assert ve.request_ttl_s(s) == 3 * 86400


def test_request_ttl_reads_durations_and_seconds():
    for raw, want in (("3d", 259200.0), ("72h", 259200.0), ("30m", 1800.0),
                      (86400, 86400.0), (86400.0, 86400.0), ("garbage", 259200.0),
                      ({"bad": 1}, 259200.0)):
        s = SimpleNamespace(verify={"request_ttl": raw})
        assert ve.request_ttl_s(s) == want, raw


# ---- is_stale: the origin clock ----------------------------------------------


def test_is_stale_uses_origin_at_over_requested_at():
    now = datetime(2026, 1, 5, 0, 0, tzinfo=timezone.utc)
    # requeued yesterday, but originally filed four days ago: stale under a 3d TTL
    stale = _req(at="2026-01-04T00:00:00+00:00",
                 origin_at="2026-01-01T00:00:00+00:00")
    assert ve.is_stale(stale, now, 3 * 86400)
    # filed yesterday, no origin stamp: fresh
    fresh = _req(at="2026-01-04T00:00:00+00:00")
    assert not ve.is_stale(fresh, now, 3 * 86400)
    # an unparseable timestamp reads as infinitely old - expires, never runs
    assert ve.is_stale(_req(at="not-a-date"), now, 3 * 86400)
    # exactly at the boundary is still serviceable (age > ttl only)
    edge = _req(at="2026-01-02T00:00:00+00:00")
    assert not ve.is_stale(edge, now, 3 * 86400)


def test_expire_record_is_a_result_not_a_code_verdict():
    rec = ve.expire_record(_req(rid="vr-x", requester="devin"), "tower")
    assert rec["type"] == "result" and rec["id"] == "vr-x"
    assert rec["install"] == "tower" and rec["outcome"] == "expired"
    assert rec["safe"] is False and rec["reasons"] == ["expired: stale request"]


def test_front_requeue_is_urgent_on_the_original_clock():
    req = _req(rid="vr-1", at="2026-01-01T00:00:00+00:00",
               origin_at="2025-12-30T00:00:00+00:00", requeues=1)
    new = ve.front_requeue(req)
    assert new["id"] != "vr-1" and new["id"].startswith("vr-")
    assert new["priority"] == "urgent"
    assert new["requeues"] == 2 and new["requeue_of"] == "vr-1"
    assert new["origin_at"] == "2025-12-30T00:00:00+00:00"
    assert new["queue_timeout_requeue"] is True
    # a record without origin_at keeps its own requested_at as the origin
    plain = ve.front_requeue(_req(at="2026-01-01T00:00:00+00:00"))
    assert plain["origin_at"] == "2026-01-01T00:00:00+00:00"


# ---- ledger: priority + origin stamps -----------------------------------------


def test_request_stamps_priority_and_origin():
    ledger = FakeLedger()
    rec = verify_lane.request(ledger, "work", "feat@abc1234", requester="t",
                              priority="urgent",
                              now="2026-01-01T00:00:00+00:00")
    assert rec["priority"] == "urgent"
    assert rec["origin_at"] == "2026-01-01T00:00:00+00:00"
    rec = verify_lane.request(ledger, "work", "feat@abc1234", requester="t",
                              now="2026-01-02T00:00:00+00:00",
                              origin_at="2026-01-01T00:00:00+00:00")
    assert "priority" not in rec and rec["origin_at"] == "2026-01-01T00:00:00+00:00"


def test_request_rejects_a_bad_priority():
    with pytest.raises(ValueError):
        verify_lane.request(FakeLedger(), "work", "feat@abc1234", requester="t",
                            priority="critical")


def test_open_requests_sorts_urgent_first_then_oldest():
    records = [
        _req("vr-normal-old", at="2026-01-01T00:00:00+00:00"),
        _req("vr-urgent-new", at="2026-01-03T00:00:00+00:00", priority="urgent"),
        _req("vr-urgent-old", at="2026-01-02T00:00:00+00:00", priority="urgent"),
        _req("vr-normal-new", at="2026-01-02T00:00:00+00:00"),
    ]
    assert [r["id"] for r in verify_lane.open_requests(records)] == [
        "vr-urgent-old", "vr-urgent-new", "vr-normal-old", "vr-normal-new"]


# ---- the lane pass ------------------------------------------------------------


def test_a_stale_open_request_is_closed_expired_never_run(tmp_path):
    """A request older than request_ttl gets a stored `expired` result and a
    verdict mail - no claim, no run, no unclaimed marker, no requeue."""
    ledger = FakeLedger([_req("vr-stale", at="2025-12-30T00:00:00+00:00"),
                         _req("vr-stale-origin", at="2026-01-04T00:00:00+00:00",
                              origin_at="2025-12-30T00:00:00+00:00")])
    sent = []
    seams = _seams(ledger, sent=sent)
    out = verify_lane.run_one(tmp_path, tmp_path / "sd", "tower", seams=seams,
                              settings=_settings())
    assert out is None                      # nothing ran, nothing stayed live
    results = [r for r in ledger.records if r["type"] == "result"]
    assert {r["id"] for r in results} == {"vr-stale", "vr-stale-origin"}
    assert all(r["outcome"] == "expired" and r["safe"] is False for r in results)
    assert all(r["reasons"] == ["expired: stale request"] for r in results)
    assert not any(r["type"] == "claim" for r in ledger.records)
    assert not any(r["type"] == "unclaimed" for r in ledger.records)
    assert [k for _, k, _ in sent] == ["verdict", "verdict"]


def test_a_fresh_request_still_runs_under_the_ttl(tmp_path):
    sha = "b" * 40
    ledger = FakeLedger([_req(at="2026-01-04T23:00:00+00:00", sha=sha)])
    rep = verify.Report(branch="feat", head=sha, safe=True, base="main",
                        counts={"passed": 1, "failed": 0, "error": 0,
                                "skipped": 0}, line="safe-merge: verified bbb")
    seams = _seams(ledger, git_fn=lambda repo, *a, **k: (0, sha),
                   verify_fn=lambda *a, **k: rep)
    out = verify_lane.run_one(tmp_path, tmp_path / "sd", "tower", seams=seams,
                              settings=_settings())
    assert out["outcome"] == "safe"


def test_a_stale_request_is_expired_not_requeued(tmp_path):
    """The old bug: a request past request_timeout got a requeue that stamped
    a fresh requested_at, resetting its clock forever. Under the TTL a stale
    request never reaches the requeue branch at all."""
    ledger = FakeLedger([_req("vr-old", at="2025-12-30T00:00:00+00:00",
                              requeues=0)])
    seams = _seams(ledger)
    verify_lane.run_one(tmp_path, tmp_path / "sd", "tower", seams=seams,
                        settings=_settings())
    assert not any(r["type"] == "requeued" for r in ledger.records)
    assert not any(r.get("requeue_of") == "vr-old" for r in ledger.records)
    assert [r["outcome"] for r in ledger.records if r["type"] == "result"] == \
        ["expired"]


def test_an_expiry_requeue_keeps_the_original_clock(tmp_path):
    """A request past the 2h wait bound but under the TTL is still requeued -
    and the copy carries origin_at forward so a requeue is a fresh wait,
    never a fresh life."""
    ledger = FakeLedger([_req("vr-1", at="2026-01-04T20:00:00+00:00")])
    seams = _seams(ledger)                      # now = 2026-01-05 00:00: past 2h
    verify_lane.run_one(tmp_path, tmp_path / "sd", "tower", seams=seams,
                        settings=_settings())
    copy = next(r for r in ledger.records
                if r["type"] == "request" and r["id"] != "vr-1")
    assert copy["requeue_of"] == "vr-1"
    assert copy["origin_at"] == "2026-01-04T20:00:00+00:00"
    assert any(r["type"] == "requeued" and r["id"] == "vr-1"
               for r in ledger.records)
    # ...and a requeued copy past the TTL expires instead of requeueing again:
    ledger2 = FakeLedger([
        copy, {"type": "request", "id": "vr-1",
               "repo": "work", "branch": "feat", "sha": "a" * 40,
               "requester": "devin", "requested_at": "2026-01-04T20:00:00+00:00",
               "base": "main"},
        {"type": "requeued", "id": "vr-1", "requeued_as": copy["id"],
         "at": "2026-01-05T00:00:00+00:00"},
    ])
    copy2 = dict(copy)
    copy2["origin_at"] = "2025-12-30T00:00:00+00:00"   # original filing: stale
    ledger2.records[0] = copy2
    verify_lane.run_one(tmp_path, tmp_path / "sd", "tower",
                        seams=_seams(ledger2), settings=_settings())
    assert not any(r["type"] == "requeued" and r["id"] == copy["id"]
                   for r in ledger2.records)
    assert any(r["type"] == "result" and r["id"] == copy["id"]
               and r["outcome"] == "expired" for r in ledger2.records)


def test_this_installs_own_stale_claim_is_closed_not_re_served(tmp_path):
    """The own-claim loop had no age check: a claim left open could be
    re-served for days. Under the TTL it is closed `expired` before the
    marker is even read."""
    ledger = FakeLedger([
        _req("vr-own", at="2025-12-30T00:00:00+00:00"),
        {"type": "claim", "id": "vr-own", "install": "tower",
         "at": "2025-12-30T00:01:00+00:00"},
    ])
    sent = []
    seams = _seams(ledger, sent=sent)
    out = verify_lane.run_one(tmp_path, tmp_path / "sd", "tower", seams=seams,
                              settings=_settings())
    assert out is None
    results = [r for r in ledger.records if r["type"] == "result"]
    assert [r["outcome"] for r in results] == ["expired"]
    assert results[0]["id"] == "vr-own" and results[0]["install"] == "tower"
    assert [k for _, k, _ in sent] == ["verdict"]


def test_urgent_requests_are_served_before_older_normal_ones(tmp_path):
    """Priority order reaches the claim: the newest urgent request runs
    before an older normal one, RAM fit and the heavy gate unchanged."""
    sha = "b" * 40
    ledger = FakeLedger([
        _req("vr-normal", at="2026-01-04T22:30:00+00:00", sha=sha),
        _req("vr-urgent", at="2026-01-04T23:30:00+00:00", sha=sha,
             priority="urgent"),
    ])
    rep = verify.Report(branch="feat", head=sha, safe=True, base="main",
                        counts={"passed": 1, "failed": 0, "error": 0,
                                "skipped": 0}, line="safe-merge: verified bbb")
    seams = _seams(ledger, git_fn=lambda repo, *a, **k: (0, sha),
                   verify_fn=lambda *a, **k: rep)
    out = verify_lane.run_one(tmp_path, tmp_path / "sd", "tower", seams=seams,
                              settings=_settings())
    assert out["id"] == "vr-urgent"


def test_urgent_prs_config_puts_a_request_first(tmp_path):
    """`[verify_lane] urgent_prs`: the escape hatch for an unlabelled
    hard-stop fix - the request's own stamp is not needed."""
    sha = "b" * 40
    ledger = FakeLedger([
        _req("vr-normal", at="2026-01-04T22:30:00+00:00", sha=sha),
        _req("vr-pr", at="2026-01-04T23:30:00+00:00", sha=sha, pr=1088),
    ])
    rep = verify.Report(branch="feat", head=sha, safe=True, base="main",
                        counts={"passed": 1, "failed": 0, "error": 0,
                                "skipped": 0}, line="safe-merge: verified bbb")
    seams = _seams(ledger, git_fn=lambda repo, *a, **k: (0, sha),
                   verify_fn=lambda *a, **k: rep)
    out = verify_lane.run_one(tmp_path, tmp_path / "sd", "tower", seams=seams,
                              settings=_settings(
                                  verify_lane_cfg={"urgent_prs": [1088]}))
    assert out["id"] == "vr-pr"


def test_a_queue_timeout_requeues_once_at_the_front(tmp_path):
    """A run that never got the suite slot is no verdict: outcome
    queue-timeout, no 'runner crashed' anywhere, and one urgent requeue on
    the original clock. A second queue-timeout stores the final result."""
    sha = "b" * 40
    ledger = FakeLedger([_req("vr-1", at="2026-01-04T23:00:00+00:00",
                              sha=sha, origin_at="2026-01-02T12:00:00+00:00")])
    rep = verify.Report(
        branch="feat", head=sha, safe=False, base="main",
        queue_timeout=True,
        reasons=["timeout (queue wait): HeavySlotTimeout: heavy test slot: "
                 "no slot free after 2700s (limit 2700s, slots 1); held by "
                 "pid 16228 (verify AgentFlow feat) - verify work feat did "
                 "not start"])
    seams = _seams(ledger, git_fn=lambda repo, *a, **k: (0, sha),
                   verify_fn=lambda *a, **k: rep)
    out = verify_lane.run_one(tmp_path, tmp_path / "sd", "tower", seams=seams,
                              settings=_settings())
    assert out["outcome"] == "queue-timeout"
    assert all("runner crashed" not in r for r in out["reasons"])
    result = next(r for r in ledger.records if r["type"] == "result")
    assert result["outcome"] == "queue-timeout" and result["safe"] is False
    new = next(r for r in ledger.records if r["type"] == "request"
               and r["id"] != "vr-1")
    assert new["priority"] == "urgent" and new["requeue_of"] == "vr-1"
    assert new["requeues"] == 1 and new["queue_timeout_requeue"] is True
    assert new["origin_at"] == "2026-01-02T12:00:00+00:00"
    # The requeued copy times out again: the final result, no third life.
    ledger2 = FakeLedger([
        new,
        {"type": "result", "id": "vr-1", "outcome": "queue-timeout",
         "safe": False},
    ])
    seams2 = _seams(ledger2, git_fn=lambda repo, *a, **k: (0, sha),
                    verify_fn=lambda *a, **k: rep)
    out2 = verify_lane.run_one(tmp_path, tmp_path / "sd", "tower",
                               seams=seams2, settings=_settings())
    assert out2["outcome"] == "queue-timeout"
    assert not any(r["type"] == "request"
                   and r["id"] not in {"vr-1", new["id"]}
                   for r in ledger2.records)
