"""The verify lane's request pass names every request it passes over in the
lane log: a lost claim, a claim that raised RelayError (which never stops the
pass), a heavy-gate hold, and the ids an allow-list skip left pending.

Fakes only (tmp_path, fake ledger, recording seams, no sleeps, no real suite).
"""

import os
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from agentflow_loop import (heavy_gate, mailbox_relay, verify, verify_lane,
                            verify_lane_pr_scan)

SHA = "b" * 40


@pytest.fixture(autouse=True)
def _lane_lock_guard(monkeypatch):
    monkeypatch.setattr(verify_lane, "LOCK_NAME",
                        f"agentflow-verify-lane-test-claim-log-{os.getpid()}.lock")
    yield
    for holder in list(verify_lane._LOCKS):
        verify_lane._LOCKS.pop(holder).release()


class Ledger:
    def __init__(self, records=(), claim_fn=None):
        self.records = [dict(r) for r in records]
        self.claim_fn = claim_fn

    def read(self):
        return list(self.records)

    def append(self, rec, message=""):
        self.records.append(dict(rec))

    def claim(self, rid, install):
        if self.claim_fn is not None:
            hit = self.claim_fn(rid)
            if hit is not None:
                return hit
        if verify_lane._claimable(verify_lane._fold(self.records).get(rid)):
            self.records.append({"type": "claim", "id": rid, "install": install,
                                 "at": "2026-01-01T00:00:00+00:00"})
            return True
        return False

    def mark_unclaimed(self, rid, install):
        return False


def _req(rid, repo="work", at="2026-01-01T00:30:00+00:00", **extra):
    rec = {"type": "request", "id": rid, "repo": repo, "branch": "feat",
           "sha": SHA, "requester": "devin", "requested_at": at,
           "min_free_ram_gb": 6.0, "base": "main"}
    rec.update(extra)
    return rec


def _settings(**verify_cfg):
    cfg = {"accept_requests": True}
    cfg.update(verify_cfg)
    return SimpleNamespace(verify=cfg, limits=SimpleNamespace(min_free_ram_gb=4.0))


def _rig(monkeypatch, ledger, events, logged):
    """Seams whose scan/verify record into `events`; the PR scan is patched."""
    monkeypatch.setattr(verify_lane_pr_scan, "scan",
                        lambda *a, **k: events.append("scan"))
    monkeypatch.setattr(verify_lane, "candidates",
                        lambda *a, **k: events.append("candidates") or [])

    def fake_verify(*a, **k):
        events.append("run")
        return verify.Report(branch="feat", head=SHA, safe=True, base="main",
                             counts={"passed": 1, "failed": 0, "error": 0,
                                     "skipped": 0}, line="safe-merge: verified bbb")
    return SimpleNamespace(
        scan=lambda root: [], git=lambda repo, *a, **k: (0, SHA), ledger=ledger,
        free_ram=lambda: 20.0, mail=lambda to, kind, text: None,
        render=verify.render, log=logged.append, verify=fake_verify,
        now=lambda: datetime(2026, 1, 1, 1, 0, tzinfo=timezone.utc))


def _pass(tmp_path, seams, settings):
    return verify_lane.run_one(tmp_path, tmp_path / "sd", "tower", seams=seams,
                               settings=settings)


def test_a_request_and_the_candidate_walk_through_run_one(monkeypatch, tmp_path):
    """The real serve pass runs an urgent request ahead of an older normal one,
    and neither the PR scan nor the Review candidate walk runs behind it."""
    events, logged = [], []
    ledger = Ledger([_req("vr-old"), _req("vr-urg", priority="urgent")])
    out = _pass(tmp_path, _rig(monkeypatch, ledger, events, logged), _settings())
    assert out["id"] == "vr-urg"
    assert events == ["run"]

    events.clear()
    empty = Ledger([])
    assert _pass(tmp_path, _rig(monkeypatch, empty, events, logged),
                 _settings()) is None
    assert events == ["scan", "candidates"]  # nothing queued: scan, then walk


def test_a_lost_claim_is_logged_and_the_next_request_runs(monkeypatch, tmp_path):
    events, logged = [], []
    ledger = Ledger([_req("vr-urg", priority="urgent"), _req("vr-norm")],
                    claim_fn=lambda rid: False if rid == "vr-urg" else None)
    out = _pass(tmp_path, _rig(monkeypatch, ledger, events, logged), _settings())
    assert out["id"] == "vr-norm"
    assert any("request vr-urg passed over: claim lost" in l for l in logged)
    assert not any("vr-norm passed over" in l for l in logged)


def test_a_relay_error_on_claim_is_logged_and_does_not_stop_the_pass(
        monkeypatch, tmp_path):
    def boom(rid):
        if rid == "vr-urg":
            raise mailbox_relay.RelayError("could not push after 5 tries")
    events, logged = [], []
    ledger = Ledger([_req("vr-urg", priority="urgent"), _req("vr-norm")],
                    claim_fn=boom)
    out = _pass(tmp_path, _rig(monkeypatch, ledger, events, logged), _settings())
    assert out["id"] == "vr-norm"            # the pass went on to the next request
    assert any("request vr-urg passed over: claim raised RelayError: could not "
               "push after 5 tries" in l for l in logged)


def test_a_relay_error_on_the_only_claim_never_crashes_the_lane(
        monkeypatch, tmp_path):
    def boom(rid):
        raise mailbox_relay.RelayError("relay down")
    events, logged = [], []
    ledger = Ledger([_req("vr-urg", priority="urgent")], claim_fn=boom)
    seams = _rig(monkeypatch, ledger, events, logged)
    assert _pass(tmp_path, seams, _settings()) is None
    assert "run" not in events and "scan" in events   # the pass carried on


def test_a_heavy_gate_hold_names_the_request(monkeypatch, tmp_path):
    monkeypatch.setattr(
        heavy_gate, "admit",
        lambda *a, **k: heavy_gate.Decision(False, "slot held by pid 7", "verify"))
    events, logged = [], []
    ledger = Ledger([_req("vr-urg", priority="urgent")])
    out = _pass(tmp_path, _rig(monkeypatch, ledger, events, logged), _settings())
    assert out is None and "run" not in events
    assert any("urgent request vr-urg held: heavy-gate refused (slot held by "
               "pid 7)" in l for l in logged)


def test_the_allowlist_skip_names_the_request_ids_and_repos(monkeypatch, tmp_path):
    events, logged = [], []
    ledger = Ledger([_req("vr-x", repo="PokeAgent"), _req("vr-y", repo="Other")])
    s = _settings()
    s.verify_lane = {"repos": ["work"]}
    assert _pass(tmp_path, _rig(monkeypatch, ledger, events, logged), s) is None
    lines = [l for l in logged if "outside [verify_lane] repos" in l]
    assert len(lines) == 1                   # once per pass, not once per sweep
    assert "skipped 2 open request(s)" in lines[0]
    assert "vr-x(PokeAgent)" in lines[0] and "vr-y(Other)" in lines[0]
