"""verify_cloud_lane (Verify_Cloud_Lane directive, P1): the linux cloud peer's
serve filter, the remote stop flag, the Tower-side orphan sweep and
`agentflow verify cloud status|stop|resume`.

Hermetic: a FakeLedger over a FakeBranch, an injected clock and platform -
no relay, no real suite.
"""

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import verify, verify_cloud_lane, verify_lane, verify_ledger

NOW = datetime(2026, 1, 1, 1, 0, tzinfo=timezone.utc)


class FakeBranch:
    """The relay branch's fetch/read/append surface the stop flag needs."""

    def __init__(self, body="", fetch_error=None):
        self.body, self.fetch_error = body, fetch_error

    def fetch(self):
        if self.fetch_error:
            raise self.fetch_error
        return "tip0"

    def read(self, path, tip):
        return self.body if path == verify_cloud_lane.CLOUD_STOP_PATH else ""

    def append(self, path, records, message=""):
        self.body += "".join(json.dumps(r, sort_keys=True) + "\n"
                             for r in records)


class FakeLedger:
    """`verify/requests.jsonl` plus the CAS writes - and a `.branch`, which
    the test_verify_lane FakeLedger does not carry (the stop flag lives on
    the relay branch, a sibling of the requests file)."""

    def __init__(self, records=(), branch=None):
        self.records = [dict(r) for r in records]
        self.branch = branch or FakeBranch()

    def read(self):
        return list(self.records)

    def append(self, rec, message=""):
        self.records.append(dict(rec))

    def claim(self, rid, install):
        if verify_ledger._claimable(verify_ledger._fold(self.records).get(rid)):
            self.records.append({"type": "claim", "id": rid, "install": install,
                                 "at": "2026-01-01T00:00:00+00:00"})
            return True
        return False

    def mark_unclaimed(self, rid, install):
        if verify_ledger._claimable(verify_ledger._fold(self.records).get(rid)):
            self.records.append({"type": "unclaimed", "id": rid,
                                 "install": install,
                                 "at": "2026-01-01T00:00:00+00:00"})
            return True
        return False

    def close_claimed(self, rid, install, result, new_rec=None):
        """The same CAS the real Ledger._guarded enforces: the claim must
        still be unanswered, then result (and its requeue) land together."""
        if verify_ledger._claimed_unanswered(
                verify_ledger._fold(self.records).get(rid)):
            self.records.append(dict(result))
            if new_rec:
                self.records.append(dict(new_rec))
            return True
        return False


def _req(rid="vr-1", repo="work", branch="feat", sha="a" * 40, *,
         requester="devin", at="2026-01-01T00:00:00+00:00", ram_gb=6.0, **extra):
    rec = {"type": "request", "id": rid, "repo": repo, "branch": branch,
           "sha": sha, "requester": requester, "requested_at": at,
           "min_free_ram_gb": ram_gb, "base": "main"}
    rec.update(extra)
    return rec


def _settings(cloud=None, lane_repos=None, protected=(), name="tower"):
    s = SimpleNamespace(verify={"accept_requests": True},
                        limits=SimpleNamespace(min_free_ram_gb=4.0),
                        name=name, protected=frozenset(protected))
    if cloud is not None:
        s.verify["cloud"] = cloud
    if lane_repos is not None:
        s.verify_lane = {"repos": lane_repos}
    return s


def _seams(ledger, *, platform="win32", free_ram=20.0, verify_fn=None,
           sent=None, logged=None, git_fn=None, now=None):
    """The seams _serve_request touches: fake ledger, RAM, verify, mail,
    log - and `platform`, which the cloud serve filter reads through the
    seam instead of sys.platform."""
    return SimpleNamespace(
        scan=lambda root: [],
        git=git_fn or (lambda repo, *a, **k: (0, "")),
        ledger=ledger,
        free_ram=lambda: free_ram,
        mail=lambda to, kind, text: (sent if sent is not None else [])
        .append((to, kind, text)),
        render=verify.render,
        platform=platform,
        log=lambda line: (logged if logged is not None else []).append(line),
        now=now or (lambda: NOW),
        verify=verify_fn or (lambda *a, **k:
                             pytest.fail("no request should have run")))


def _serve(tmp_path, settings, seams, holder="tower"):
    """One lane pass, the way test_verify_lane.py drives it."""
    return verify_lane.run_one(tmp_path, tmp_path / "sd", holder,
                               seams=seams, settings=settings)


# ---- the serve filter ------------------------------------------------------------------------


def test_serve_unset_behaves_exactly_as_before(tmp_path):
    """[verify.cloud] absent: a Windows install still claims a cloud_ok
    request - it is an ordinary request to any install that did not opt in."""
    sha = "b" * 40
    ledger = FakeLedger([_req(sha=sha, cloud_ok=True)])
    rep = verify.Report(branch="feat", head=sha, safe=True)
    seams = _seams(ledger, git_fn=lambda repo, *a, **k: (0, sha),
                   verify_fn=lambda *a, **k: rep)
    out = _serve(tmp_path, _settings(), seams)
    assert out is not None and out["install"] == "tower"
    assert [r["type"] for r in ledger.records] == \
        ["request", "claim", "result"]


def test_serve_false_is_also_a_no_op(tmp_path):
    sha = "b" * 40
    ledger = FakeLedger([_req(sha=sha, cloud_ok=True)])
    rep = verify.Report(branch="feat", head=sha, safe=True)
    seams = _seams(ledger, git_fn=lambda repo, *a, **k: (0, sha),
                   verify_fn=lambda *a, **k: rep)
    out = _serve(tmp_path, _settings(cloud={"serve": False}), seams)
    assert out is not None and out["outcome"] == "safe"


def test_accept_true_serve_unset_serves_everything(tmp_path):
    """`accept` is the Tower's evidence side - it never feeds the serve
    filter: a win32 install with accept=true and no serve serves a cloud_ok
    request as an ordinary one."""
    sha = "b" * 40
    ledger = FakeLedger([_req(sha=sha, cloud_ok=True)])
    rep = verify.Report(branch="feat", head=sha, safe=True)
    seams = _seams(ledger, git_fn=lambda repo, *a, **k: (0, sha),
                   verify_fn=lambda *a, **k: rep)
    out = _serve(tmp_path, _settings(cloud={"accept": True}), seams)
    assert out is not None and out["outcome"] == "safe"


def test_serve_true_on_nonlinux_logs_and_never_drops(tmp_path):
    """serve=true on a non-linux install is a misconfiguration: one lane-log
    refusal, and requests - ordinary and cloud_ok alike - are still served."""
    sha = "b" * 40
    ledger = FakeLedger([_req(sha=sha)])
    logged = []
    rep = verify.Report(branch="feat", head=sha, safe=True)
    seams = _seams(ledger, platform="win32", logged=logged,
                   git_fn=lambda repo, *a, **k: (0, sha),
                   verify_fn=lambda *a, **k: rep)
    out = _serve(tmp_path, _settings(cloud={"serve": True}), seams)
    assert out is not None and out["outcome"] == "safe"
    assert [r["type"] for r in ledger.records] == \
        ["request", "claim", "result"]
    assert any("non-linux" in line for line in logged)


def test_linux_peer_serves_only_the_cloud_requests(tmp_path):
    """linux + serve: only tier=full + cloud_ok + allowlisted + unprotected
    requests are claimed; every other shape is left open and untouched."""
    sha = "b" * 40
    ledger = FakeLedger([
        _req("vr-other-repo", repo="other", cloud_ok=True),     # not allowlisted
        _req("vr-tiered", tier="targeted", cloud_ok=True),      # not full
        _req("vr-plain"),                                       # no cloud_ok
        _req("vr-cloud", sha=sha, cloud_ok=True),               # the one it serves
    ])
    rep = verify.Report(branch="feat", head=sha, safe=True)
    seams = _seams(ledger, platform="linux",
                   git_fn=lambda repo, *a, **k: (0, sha),
                   verify_fn=lambda *a, **k: rep)
    out = _serve(tmp_path,
                 _settings(cloud={"serve": True, "repos": ["work"]},
                           lane_repos=["work", "other"]),
                 seams, holder="cloud-1")
    assert out is not None and out["id"] == "vr-cloud"
    assert out["install"] == "cloud-1"
    # Only the eligible request was claimed; the rest stayed open, untouched.
    assert [r["id"] for r in verify_ledger.open_requests(ledger.records)] == \
        ["vr-other-repo", "vr-tiered", "vr-plain"]


@pytest.mark.parametrize("repos", [[], "oops", 42])
def test_linux_peer_empty_or_malformed_repos_serves_nothing(tmp_path, repos):
    ledger = FakeLedger([_req(cloud_ok=True)])
    seams = _seams(ledger, platform="linux")
    assert _serve(tmp_path,
                  _settings(cloud={"serve": True, "repos": repos},
                            lane_repos=["work"]),
                  seams) is None
    assert [r["type"] for r in ledger.records] == ["request"]


def test_serve_true_without_explicit_verify_lane_repos_refuses(tmp_path):
    """serve=true needs an explicit [verify_lane] repos - the lane's
    default-open allow-list is exactly what a cloud peer must not inherit."""
    ledger = FakeLedger([_req(cloud_ok=True)])
    logged = []
    seams = _seams(ledger, platform="linux", logged=logged)
    assert _serve(tmp_path,
                  _settings(cloud={"serve": True, "repos": ["work"]}),
                  seams) is None
    assert [r["type"] for r in ledger.records] == ["request"]
    assert any("[verify_lane] repos" in line for line in logged)


def test_a_protected_repo_is_never_served(tmp_path):
    """`[repos] protected` wins over the cloud allowlist: the request is left
    open for nobody, never claimed by the cloud peer."""
    ledger = FakeLedger([_req(cloud_ok=True)])
    seams = _seams(ledger, platform="linux")
    assert _serve(tmp_path,
                  _settings(cloud={"serve": True, "repos": ["work"]},
                            lane_repos=["work"], protected=("work",)),
                  seams) is None
    assert [r["type"] for r in ledger.records] == ["request"]


def test_merge_ready_protected_is_never_served(tmp_path, monkeypatch):
    from agentflow_loop import merge_ready
    monkeypatch.setattr(merge_ready, "PROTECTED", frozenset({"work"}))
    ledger = FakeLedger([_req(cloud_ok=True)])
    seams = _seams(ledger, platform="linux")
    assert _serve(tmp_path,
                  _settings(cloud={"serve": True, "repos": ["work"]},
                            lane_repos=["work"]),
                  seams) is None
    assert [r["type"] for r in ledger.records] == ["request"]


@pytest.mark.parametrize("cloud", ["oops", 42, {"serve": "yes"}, []])
def test_a_malformed_cloud_table_reads_as_off_and_never_raises(tmp_path, cloud):
    sha = "b" * 40
    ledger = FakeLedger([_req(sha=sha, cloud_ok=True)])
    seams = _seams(ledger, platform="linux")
    # The malformed value is off: the request behaves like an ordinary one -
    # and a linux install with no serve never filters it either way.
    rep = verify.Report(branch="feat", head=sha, safe=True)
    seams.git = lambda repo, *a, **k: (0, sha)
    seams.verify = lambda *a, **k: rep
    out = _serve(tmp_path, _settings(cloud=cloud), seams)
    assert out is not None
    assert verify_cloud_lane.serve_enabled(_settings(cloud=cloud)) is False


# ---- the remote stop flag --------------------------------------------------------------------


def test_stop_then_resume_round_trips_with_no_delete(tmp_path):
    branch = FakeBranch()
    ledger = FakeLedger(branch=branch)
    assert verify_cloud_lane.stopped(ledger) is False
    verify_cloud_lane.set_stopped(ledger, True, by="t")
    assert verify_cloud_lane.stopped(ledger) is True
    verify_cloud_lane.set_stopped(ledger, False, by="t")
    assert verify_cloud_lane.stopped(ledger) is False
    # Tombstone log: nothing was ever deleted - the latest line wins.
    assert len(branch.body.splitlines()) == 2
    state = verify_cloud_lane.stop_state(ledger)
    assert state["stopped"] is False and state["by"] == "t"


def test_the_flag_survives_a_fresh_state_dir(tmp_path):
    """A one-shot container's local state vanishes with it; the flag lives on
    the relay branch, so a brand-new ledger still sees `stop`."""
    branch = FakeBranch()
    verify_cloud_lane.set_stopped(FakeLedger(branch=branch), True, by="t")
    assert verify_cloud_lane.stopped(FakeLedger(branch=branch)) is True


def test_an_unreadable_relay_or_unparsable_line_fails_closed():
    err = FakeBranch(fetch_error=RuntimeError("relay down"))
    assert verify_cloud_lane.stopped(FakeLedger(branch=err)) is True
    junk = FakeBranch(body='{"stopped": true}\nnot-json\n')
    assert verify_cloud_lane.stopped(FakeLedger(branch=junk)) is True
    junk2 = FakeBranch(body='{"stopped": false}\n{"not_stopped": 1}\n')
    assert verify_cloud_lane.stopped(FakeLedger(branch=junk2)) is True
    # No branch object at all fails closed too (a ledger that cannot read).
    assert verify_cloud_lane.stopped(object()) is True


def test_a_stopped_peer_serves_nothing(tmp_path):
    branch = FakeBranch()
    ledger = FakeLedger([_req(cloud_ok=True)], branch=branch)
    verify_cloud_lane.set_stopped(ledger, True, by="t")
    seams = _seams(ledger, platform="linux")
    assert _serve(tmp_path,
                  _settings(cloud={"serve": True, "repos": ["work"]},
                            lane_repos=["work"]),
                  seams) is None
    assert [r["type"] for r in ledger.records] == ["request"]


def test_a_resumed_peer_serves_again(tmp_path):
    sha = "b" * 40
    branch = FakeBranch()
    ledger = FakeLedger([_req(cloud_ok=True)], branch=branch)
    verify_cloud_lane.set_stopped(ledger, True, by="t")
    verify_cloud_lane.set_stopped(ledger, False, by="t")
    rep = verify.Report(branch="feat", head=sha, safe=True)
    seams = _seams(ledger, platform="linux",
                   git_fn=lambda repo, *a, **k: (0, sha),
                   verify_fn=lambda *a, **k: rep)
    out = _serve(tmp_path,
                 _settings(cloud={"serve": True, "repos": ["work"]},
                           lane_repos=["work"]),
                 seams, holder="cloud-1")
    assert out is not None and out["install"] == "cloud-1"


# ---- the Tower-side orphan sweep --------------------------------------------------------------


def _orphaned(rid="vr-1", claim_at="2026-01-01T00:00:00+00:00", **req_kw):
    """A request claimed by the cloud peer 60 minutes ago, never answered."""
    req_kw.setdefault("cloud_ok", True)
    return [_req(rid, **req_kw),
            {"type": "claim", "id": rid, "install": "claude-cloud",
             "at": claim_at}]


def test_an_old_cloud_claim_is_closed_cloud_lost_and_requeued_once(tmp_path):
    ledger = FakeLedger(_orphaned())
    settings = _settings(cloud={"peers": ["claude-cloud"]}, name="tower")
    assert verify_cloud_lane.sweep_orphans(settings, ledger, ledger.read(),
                                           now=NOW) == 1
    kinds = [r["type"] for r in ledger.records]
    assert kinds == ["request", "claim", "result", "request"]
    result, new = ledger.records[2], ledger.records[3]
    assert result["outcome"] == "cloud-lost" and result["safe"] is False
    assert result["install"] == "tower"
    assert result["reasons"] == ["cloud peer lost mid-suite"]
    assert new["cloud_ok"] is False and new["requeue_of"] == "vr-1"
    assert new["requeues"] == 1 and new["id"] != "vr-1"
    # The requeued request is an ordinary Tower request now.
    assert [r["id"] for r in verify_ledger.open_requests(ledger.records)] == \
        [new["id"]]


def test_a_late_cloud_result_loses_the_first_wins_fold(tmp_path):
    """After the sweep's close lands, a cloud result that arrives later is
    folded away - the Tower's cloud-lost is the answer that counts."""
    ledger = FakeLedger(_orphaned())
    settings = _settings(cloud={"peers": ["claude-cloud"]}, name="tower")
    verify_cloud_lane.sweep_orphans(settings, ledger, ledger.read(), now=NOW)
    ledger.append({"type": "result", "id": "vr-1", "install": "claude-cloud",
                   "outcome": "safe", "safe": True})
    folded = verify_ledger._fold(ledger.records)["vr-1"]
    assert folded["result"]["outcome"] == "cloud-lost"


def test_a_second_cloud_loss_is_not_requeued_and_the_requester_is_mailed(tmp_path):
    """The requeue's own request carries explicit `cloud_ok: false`; if a
    cloud peer claims even that and dies, it is closed for good - no second
    requeue - and the requester hears it."""
    records = [_req("vr-2", cloud_ok=False, requeue_of="vr-1", requeues=1),
               {"type": "claim", "id": "vr-2", "install": "claude-cloud",
                "at": "2026-01-01T00:00:00+00:00"}]
    ledger = FakeLedger(records)
    sent = []
    settings = _settings(cloud={"peers": ["claude-cloud"]}, name="tower")
    assert verify_cloud_lane.sweep_orphans(
        settings, ledger, ledger.read(), now=NOW,
        mail=lambda to, kind, text: sent.append((to, kind, text))) == 1
    assert [r["type"] for r in ledger.records] == \
        ["request", "claim", "result"]
    assert ledger.records[-1]["outcome"] == "cloud-lost"
    assert sent and sent[0][0] == "devin" and "cloud-lost" in sent[0][2]
    assert verify_ledger.open_requests(ledger.records) == []


def test_a_younger_claim_and_a_non_peer_claim_are_untouched(tmp_path):
    ledger = FakeLedger(
        _orphaned("vr-young", claim_at="2026-01-01T00:20:00+00:00") +
        [_req("vr-other"),
         {"type": "claim", "id": "vr-other", "install": "laptop",
          "at": "2026-01-01T00:00:00+00:00"}])
    settings = _settings(cloud={"peers": ["claude-cloud"],
                                "orphan_after_min": 45})
    assert verify_cloud_lane.sweep_orphans(settings, ledger, ledger.read(),
                                           now=NOW) == 0
    assert [r["type"] for r in ledger.records] == \
        ["request", "claim", "request", "claim"]


def test_the_sweep_runs_on_the_tower_lane_pass(tmp_path):
    """The hook itself: an ordinary Tower pass (no serve) matures the old
    cloud claim it could never see through a vanished started marker."""
    ledger = FakeLedger(_orphaned())
    seams = _seams(ledger)
    _serve(tmp_path, _settings(cloud={"peers": ["claude-cloud"]}), seams)
    results = [r for r in ledger.records if r["type"] == "result"]
    assert results and results[0]["outcome"] == "cloud-lost"


# ---- `agentflow verify cloud status|stop|resume` -----------------------------------------------


def test_status_text_reports_flags_requests_and_claims(tmp_path):
    ledger = FakeLedger(_orphaned() + [_req("vr-open", cloud_ok=True)])
    settings = _settings(cloud={"serve": True, "accept": True,
                              "repos": ["work"], "peers": ["claude-cloud"]})
    text = verify_cloud_lane.status_text(settings, ledger, now=NOW)
    assert "serve: on" in text and "accept: on" in text
    assert "not stopped" in text
    assert "vr-open" in text and "vr-1" in text and "ORPHANED" in text


def test_status_text_shows_the_flag_state_and_reason(tmp_path):
    ledger = FakeLedger(
        branch=FakeBranch(body='{"stopped": true, "at": "t1", "by": "x"}\n'))
    text = verify_cloud_lane.status_text(_settings(), ledger, now=NOW)
    assert "STOPPED" in text and "by x" in text


def test_cloud_main_usage_and_status_and_stop(tmp_path, capsys, monkeypatch):
    from tests_loop.test_verify_lane import install_config
    cfg = install_config(tmp_path)
    ledger = FakeLedger()
    monkeypatch.setattr(verify_lane, "default_ledger",
                        lambda settings=None: ledger)
    assert verify_lane.cloud_main(SimpleNamespace(extra=["bogus"],
                                                  config=str(cfg))) == 2
    assert "usage:" in capsys.readouterr().out
    assert verify_lane.cloud_main(SimpleNamespace(extra=["status"],
                                                  config=str(cfg))) == 0
    out = capsys.readouterr().out
    assert "serve: off" in out and "accept: off" in out
    assert verify_lane.cloud_main(SimpleNamespace(extra=["stop"],
                                                  config=str(cfg))) == 0
    assert verify_cloud_lane.stopped(ledger) is True
    assert "stopped" in capsys.readouterr().out
    assert verify_lane.cloud_main(SimpleNamespace(extra=["resume"],
                                                  config=str(cfg))) == 0
    assert verify_cloud_lane.stopped(ledger) is False
    assert "resumed" in capsys.readouterr().out


def test_no_secret_token_shape_lands_in_the_new_module():
    """The cloud peer names credentials, never values: the merge gate's own
    secret regexes must not match the new source or this test file."""
    from agentflow_loop import merge_defer
    here = Path(__file__).resolve().parent
    for path in (here.parent / "agentflow_loop" / "verify_cloud_lane.py",
                 Path(__file__)):
        text = path.read_text(encoding="utf-8")
        hits = [label for label, rx in merge_defer._SECRET_RES
                if rx.search(text)]
        assert hits == []
