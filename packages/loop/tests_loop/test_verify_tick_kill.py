"""Verify_Lane_Tick_Budget: the watchdog's lane exemption, the tick-killed
marker it stamps on teardown, and the lane's retry/serve rules around them.
"""

import json
import os
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agentflow_loop import tick_watchdog, verify, verify_lane, \
    verify_lane_started, verify_ledger


class FakeTimer:
    def __init__(self, interval, fn, made):
        self.interval, self.fn = interval, fn
        self.daemon = False
        self.cancelled = False
        made.append(self)

    def start(self):
        pass

    def cancel(self):
        self.cancelled = True


def _settings(tmp_path, **kw):
    sd = tmp_path / "state"
    sd.mkdir(parents=True, exist_ok=True)
    base = dict(state_dir=sd, lock_file=sd / "tick.lock",
                pulse=SimpleNamespace(stale_lock_s=900, tick_hard_budget_s=600))
    base.update(kw)
    return SimpleNamespace(**base)


def _wd(settings, made, **kw):
    logs = []
    args = dict(hard_budget_s=600, timer_factory=lambda i, f: FakeTimer(i, f, made),
                clock=lambda: 1000.0, log=logs.append)
    args.update(kw)
    wd = tick_watchdog.Watchdog(settings, **args)
    return wd, logs


def _marker(sd, repo="work", branch="feat", sha="a" * 40, *, pid=None,
            limit_s=600, at=None, extra=None):
    from agentflow_loop.verify_reports import report_path
    path = report_path(sd, repo, branch, sha).with_name(
        report_path(sd, repo, branch, sha).stem +
        verify_lane_started.STARTED_SUFFIX)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = {"pid": os.getpid() if pid is None else pid, "limit_s": float(limit_s),
            "at": 1000.0 if at is None else at}
    body.update(extra or {})
    path.write_text(json.dumps(body), encoding="utf-8")
    return path


def test_a_live_lane_run_exempts_the_tick_budget(tmp_path):
    """The 2400s boundary is a kill-SKIP while the suite's own budget stands:
    the timer re-arms and the warn line lands - never a silent pass."""
    settings = _settings(tmp_path)
    made = []
    _marker(settings.state_dir, limit_s=3600, at=1000.0)
    wd, logs = _wd(settings, made)
    tick_watchdog._active = wd
    wd._expire()
    tick_watchdog._active = None
    assert made and made[-1].interval > 0          # re-armed, not expired
    assert any("verify lane" in line and "not killing" in line for line in logs)


def test_a_lane_past_its_own_limit_dies_and_stamps_tick_killed(tmp_path):
    """A marker past limit+grace earns no exemption: the expiry runs, the
    marker is stamped tick_killed, and on_expire fires."""
    settings = _settings(tmp_path)
    made, fired = [], []
    path = _marker(settings.state_dir, limit_s=10, at=0.0)
    wd, logs = _wd(settings, made, on_expire=lambda m: fired.append(m))
    tick_watchdog._active = wd
    wd._expire()
    tick_watchdog._active = None
    assert fired and fired[0].startswith("tick hung")
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["tick_killed"]


def test_a_tick_killed_marker_retries_the_head_without_a_report(tmp_path):
    sd = tmp_path / "sd"
    path = _marker(sd, extra={"tick_killed": {"step": "verify lane", "at": 1.0}})
    c = SimpleNamespace(repo="work", branch="feat", file="D.md", sha="a" * 40,
                        sha_source="rev-parse")
    assert verify_lane_started.started_outcome(sd, c, 2000.0) is None
    assert not path.exists()
    assert verify_lane.stored_report(sd, "work", "feat", "a" * 40) is None


def test_a_genuine_stale_marker_still_matures_to_died(tmp_path):
    sd = tmp_path / "sd"
    _marker(sd, limit_s=10, at=0.0, pid=999999999)      # dead pid, past grace
    c = SimpleNamespace(repo="work", branch="feat", file="D.md", sha="a" * 40,
                        sha_source="rev-parse")
    payload = verify_lane_started.started_outcome(
        sd, c, 10_000_000.0, pid_alive=lambda *a: False)
    assert payload["outcome"] == "died"


class _FakeLedger:
    def __init__(self, records):
        self.records = list(records)
        self.appended = []

    def read(self):
        return list(self.records)

    def append(self, rec, msg=""):
        self.records.append(rec)
        self.appended.append(rec)

    def claim(self, rid, install):
        for rec in self.records:
            if rec.get("type") == "claim" and rec.get("id") == rid:
                return False
        rec = {"type": "claim", "id": rid, "install": install, "at": "t"}
        self.records.append(rec)
        return True

    def mark_unclaimed(self, rid, install):
        rec = {"type": "unclaimed", "id": rid, "install": install, "at": "t"}
        self.records.append(rec)
        self.appended.append(rec)
        return True

    def mark_requeued(self, rid, install, new_rec):
        """The real Ledger's atomic close+copy, same record order."""
        from agentflow_loop.verify_ledger import _claimable, _fold
        if not _claimable(_fold(self.records).get(rid)):
            return False
        close = {"type": "requeued", "id": rid, "install": install,
                 "requeued_as": new_rec.get("id"), "at": "t"}
        self.records.extend([close, dict(new_rec)])
        self.appended.extend([close, dict(new_rec)])
        return True


def test_an_expired_request_requeues_once_then_expires_unclaimed(tmp_path):
    """a.3: a request the lane never reached requeues once (loud), and a
    second expiry marks it unclaimed instead of silently dying."""
    sd = tmp_path / "sd"
    settings = SimpleNamespace(state_dir=sd, verify={"accept_requests": True})
    old = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
    req = {"type": "request", "id": "vr-1", "repo": "work", "branch": "feat",
           "sha": "a" * 40, "requester": "r", "requested_at": old,
           "min_free_ram_gb": 0.1, "base": "main", "tier": "full"}
    ledger = _FakeLedger([req])
    seams = SimpleNamespace(ledger=ledger, free_ram=lambda: 20.0,
                            mail=lambda *a: None)
    out = verify_lane._serve_request(tmp_path, "t", settings, seams)
    assert out is None
    assert any(r.get("requeue_of") == "vr-1" for r in ledger.appended)
    # The requeue closed the original: a `requeued` record sits on vr-1, so
    # it can never be claimed or requeued a second time.
    assert any(r.get("type") == "requeued" and r.get("id") == "vr-1"
               for r in ledger.appended)
    # Second expiry (the requeue aged out too): unclaimed, no third request.
    req2 = next(r for r in ledger.appended if r.get("requeue_of") == "vr-1")
    req2["requested_at"] = old
    ledger2 = _FakeLedger([req2])
    seams2 = SimpleNamespace(ledger=ledger2, free_ram=lambda: 20.0,
                             mail=lambda *a: None)
    assert verify_lane._serve_request(tmp_path, "t", settings, seams2) is None
    assert any(r.get("type") == "unclaimed" for r in ledger2.appended)


def test_a_requeued_request_is_closed_and_never_served_twice(tmp_path):
    """The a.3 blocker: the expiry requeue used to append the vr-* copy but
    leave the original claimable forever. Two passes must append exactly one
    replacement request and one `requeued` close - the original is dead."""
    sd = tmp_path / "sd"
    settings = SimpleNamespace(state_dir=sd, verify={"accept_requests": True})
    old = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
    req = {"type": "request", "id": "vr-1", "repo": "work", "branch": "feat",
           "sha": "a" * 40, "requester": "r", "requested_at": old,
           "min_free_ram_gb": 0.1, "base": "main", "tier": "full"}
    ledger = _FakeLedger([req])
    seams = SimpleNamespace(ledger=ledger, free_ram=lambda: 0.0,   # no headroom
                            mail=lambda *a: None)
    assert verify_lane._serve_request(tmp_path, "t", settings, seams) is None
    # Pass 2: the copy is fresh but starved on RAM - deferred, nothing appended.
    assert verify_lane._serve_request(tmp_path, "t", settings, seams) is None
    requests = [r for r in ledger.appended if r.get("type") == "request"]
    assert len(requests) == 1 and requests[0].get("requeue_of") == "vr-1"
    closes = [r for r in ledger.appended if r.get("type") == "requeued"]
    assert len(closes) == 1 and closes[0]["id"] == "vr-1"
    assert [r["id"] for r in verify_lane.open_requests(ledger.records)] \
        == [requests[0]["id"]]                     # only the copy stays open
    # And the original's slot is closed for good: no claim, no second copy.
    assert not verify_lane._claimable(
        verify_lane._fold(ledger.records)["vr-1"])


def test_mark_tick_killed_counts_kills_across_marker_rewrites(tmp_path):
    """The attempt counter lives in a sibling file, so it survives the
    marker's own remove/rewrite cycle - each kill of the same sha accumulates
    instead of resetting with every fresh marker."""
    sd = tmp_path / "sd"
    path = _marker(sd)
    assert verify_lane_started.mark_tick_killed(
        sd, pid=os.getpid(), step="verify lane", now=1.0) == 1
    stamp = json.loads(path.read_text(encoding="utf-8"))["tick_killed"]
    assert stamp["count"] == 1
    assert verify_lane_started._read_kills(path) == 1
    # The retry removes the marker; the next run writes a fresh one. The
    # counter file is what carries the count into the second kill.
    path.unlink()
    path = _marker(sd)
    assert verify_lane_started.mark_tick_killed(
        sd, pid=os.getpid(), step="verify lane", now=2.0) == 1
    assert verify_lane_started._read_kills(path) == 2
    assert verify_lane_started._kill_count(path, json.loads(
        path.read_text(encoding="utf-8"))) == 2


def test_a_tick_killed_scan_head_matures_to_died_at_the_limit(tmp_path):
    """tick_kill_max bounds the retry: under it the head re-picks (marker
    down, counter kept); at it the head settles as `died` and the counter
    resets with the lifecycle."""
    sd = tmp_path / "sd"
    c = SimpleNamespace(repo="work", branch="feat", file="D.md",
                        sha="a" * 40, sha_source="rev-parse")
    path = _marker(sd, extra={"tick_killed": {"step": "verify lane",
                                              "at": 1.0, "count": 2}})
    verify_lane_started._kills_path(path).write_text('{"count": 2}\n',
                                                  encoding="utf-8")
    assert verify_lane_started.started_outcome(
        sd, c, 2000.0, tick_kill_max=3) is None          # 2 < 3: still retries
    assert not path.exists()
    assert verify_lane_started._read_kills(path) == 2    # counter survives
    # Third kill: mark_tick_killed bumped the sibling counter to 3; the
    # fresh marker's own stamp count (1) alone would never reach the limit.
    path = _marker(sd, extra={"tick_killed": {"step": "verify lane",
                                              "at": 3.0, "count": 1}})
    verify_lane_started._kills_path(path).write_text('{"count": 3}\n',
                                                  encoding="utf-8")
    payload = verify_lane_started.started_outcome(
        sd, c, 4000.0, tick_kill_max=3)
    assert payload["outcome"] == "died"
    assert not path.exists()
    assert verify_lane_started._read_kills(path) == 0    # lifecycle over


def test_a_tick_killed_request_claim_matures_to_died_at_the_limit(tmp_path):
    """The request path shares the bound: a claim whose marker was
    tick-killed tick_kill_max times closes as `died` (result + verdict mail)
    instead of being re-served forever."""
    sd = tmp_path / "sd"
    settings = SimpleNamespace(state_dir=sd, verify={"tick_kill_max": 2})
    sha = "b" * 40
    req = {"type": "request", "id": "vr-1", "repo": "work", "branch": "feat",
           "sha": sha, "requester": "r", "requested_at": "2020-01-01T00:00:00+00:00",
           "min_free_ram_gb": 0.1, "base": "main", "tier": "full"}
    claim = {"type": "claim", "id": "vr-1", "install": "t",
             "at": "2020-01-01T00:00:00+00:00"}
    ledger = _FakeLedger([req, claim])
    marker = verify_lane_started.path_for(sd, "work", "feat", sha)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps(
        {"pid": os.getpid(), "limit_s": 10.0, "at": time.time(),
         "tick_killed": {"step": "verify lane", "at": time.time(), "count": 1}}),
        encoding="utf-8")
    verify_lane_started._kills_path(marker).write_text('{"count": 2}\n',
                                                    encoding="utf-8")
    sent = []
    seams = SimpleNamespace(ledger=ledger, free_ram=lambda: 20.0,
                            mail=lambda *a: sent.append(a), pid_alive=lambda *a: True)
    assert verify_lane._serve_request(tmp_path, "t", settings, seams) is None
    result = next(r for r in ledger.appended if r.get("type") == "result")
    assert result["outcome"] == "died"
    assert "tick-killed retry limit" in result["reasons"][0]
    assert sent and sent[0][1] == "verdict"
    assert not marker.exists()


def test_an_abbreviated_pin_prefix_matches_the_resolved_sha(tmp_path):
    """a.4: branch@<short-sha> is answered by the run, never 'moved'."""
    sd = tmp_path / "sd"
    (tmp_path / "work").mkdir(exist_ok=True)
    settings = SimpleNamespace(state_dir=sd)
    full = "a" * 39 + "b"
    req = {"type": "request", "id": "vr-9", "repo": "work", "branch": "feat",
           "sha": full[:10], "requester": "r", "base": "main", "tier": "full"}
    ledger = _FakeLedger([req])
    rep = verify.Report(branch="feat", head=full, safe=True, line="ok")
    git_calls = []

    def git(repo, *a):
        git_calls.append(a)
        if a[:1] == ("fetch",):
            return 0, ""
        if a[:1] == ("rev-parse",):
            return 0, full + "\n"
        if a[:1] == ("diff",):
            return 0, "x.py\n" if "--name-only" in a else "1\t0\tx.py\n"
        return 0, ""

    seams = SimpleNamespace(git=git, free_ram=lambda: 20.0,
                            verify=lambda *a, **k: rep,
                            mail=lambda *a: None)
    out = verify_lane._run_request(tmp_path, "t", settings, seams, ledger, req)
    assert out["outcome"] != "moved" and out["safe"] is True
    # a.6: the request-served verdict lands as a stored report too.
    assert verify_lane.stored_report(sd, "work", "feat", full) is not None


def test_a_pin_shorter_than_seven_never_runs(tmp_path):
    """A hand-edited or foreign request record bypasses request()'s check -
    _run_request still fails closed: under git's 7-char floor the pin is
    'moved', never a prefix-match on (almost) any head."""
    settings = SimpleNamespace(state_dir=tmp_path / "sd")
    (tmp_path / "work").mkdir(exist_ok=True)
    req = {"type": "request", "id": "vr-7", "repo": "work", "branch": "feat",
           "sha": "abc", "requester": "r", "base": "main", "tier": "full"}
    ledger = _FakeLedger([req])

    def git(repo, *a):
        if a[:1] == ("rev-parse",):
            return 0, "a" * 40 + "\n"
        if a[:1] == ("diff",):
            return 0, "x.py\n"
        return 0, ""

    seams = SimpleNamespace(git=git, free_ram=lambda: 20.0,
                            mail=lambda *a: None,
                            verify=lambda *a, **k: pytest.fail("no run on a short pin"))
    out = verify_lane._run_request(tmp_path, "t", settings, seams, ledger, req)
    assert out["outcome"] == "moved"


def test_a_moved_head_is_still_moved(tmp_path):
    settings = SimpleNamespace(state_dir=tmp_path / "sd")
    (tmp_path / "work").mkdir(exist_ok=True)
    req = {"type": "request", "id": "vr-8", "repo": "work", "branch": "feat",
           "sha": "b" * 10, "requester": "r", "base": "main", "tier": "full"}
    ledger = _FakeLedger([req])

    def git(repo, *a):
        if a[:1] == ("rev-parse",):
            return 0, "a" * 40 + "\n"
        if a[:1] == ("diff",):
            return 0, "x.py\n"
        return 0, ""

    seams = SimpleNamespace(git=git, free_ram=lambda: 20.0,
                            mail=lambda *a: None,
                            verify=lambda *a, **k: pytest.fail("no run on moved"))
    out = verify_lane._run_request(tmp_path, "t", settings, seams, ledger, req)
    assert out["outcome"] == "moved"


def test_the_request_floor_is_install_scoped(tmp_path):
    """a.5: a peer install's 6 GB footprint never sizes this install's floor."""
    records = [{"type": "result", "repo": "work", "tier": "full",
                "used_ram_gb": 6.0, "install": "tower"},
               {"type": "result", "repo": "work", "tier": "full",
                "used_ram_gb": 1.2, "install": "me"}]
    req = {"repo": "work", "tier": "full", "min_free_ram_gb": 6.0}
    assert verify_lane._request_need(records, req, "me") == 1.2
    # Unmeasured here: the request's own stamp stands.
    assert verify_lane._request_need(records, req, "other") == 6.0


def test_request_stamps_a_cli_floor(tmp_path):
    ledger = _FakeLedger([])
    rec = verify_ledger.request(ledger, "work", "feat@" + "a" * 40,
                                requester="r", min_free_ram_gb=1.5)
    assert rec["min_free_ram_gb"] == 1.5


def test_tier_timeout_defaults_and_config(tmp_path):
    settings = SimpleNamespace(verify={"timeouts": {"full": 7200,
                                                    "targeted": 900}})
    assert verify._tier_timeout_default(settings, "full") == 7200
    assert verify._tier_timeout_default(settings, "targeted") == 900
    assert verify._tier_timeout_default(None, "full") == 1800
    assert verify._tier_timeout_default(None, "targeted") == 3600
    assert verify._tier_timeout_default(None, "docs") == 1800
