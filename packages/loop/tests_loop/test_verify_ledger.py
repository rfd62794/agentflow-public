"""verify_ledger.suite_footprint_gb: the per-install footprint (2026-10-10 -
the laptop deferred AgentFlow/full on the Tower's 24-worker 6 GB measurement
while its own suite peaks at 1.8 GB)."""

from agentflow_loop import verify_ledger


def test_the_install_filter_never_returns_a_peers_measurement():
    records = [{"type": "result", "repo": "AgentFlow", "tier": "full",
                "install": "tower", "used_ram_gb": 6.0}]
    assert verify_ledger.suite_footprint_gb(records, "AgentFlow", "full",
                                            install="tower") == 6.0
    assert verify_ledger.suite_footprint_gb(records, "AgentFlow", "full",
                                            install="laptop") is None


def test_the_newest_record_of_the_asking_install_wins():
    records = [{"type": "result", "repo": "AgentFlow", "install": "tower",
                "used_ram_gb": 6.0},
               {"type": "result", "repo": "AgentFlow", "install": "laptop",
                "used_ram_gb": 1.8},
               {"type": "result", "repo": "AgentFlow", "install": "tower",
                "used_ram_gb": 5.2}]
    assert verify_ledger.suite_footprint_gb(records, "AgentFlow",
                                            install="tower") == 5.2
    assert verify_ledger.suite_footprint_gb(records, "AgentFlow",
                                            install="laptop") == 1.8


def test_legacy_records_without_install_match_only_an_unfiltered_read():
    records = [{"type": "result", "repo": "AgentFlow", "used_ram_gb": 4.0}]
    assert verify_ledger.suite_footprint_gb(records, "AgentFlow") == 4.0
    assert verify_ledger.suite_footprint_gb(records, "AgentFlow",
                                            install="laptop") is None


class _FakeBranch:
    """A relay branch whose `_commit` has the REAL signature: it is bound to
    mailbox_relay.Branch._commit, so a caller that passes the old
    (tip, path, body, message) form fails here exactly as it did live."""

    remote, branch, repo = "origin", "claude/mailbox-relay", "."

    def __init__(self, body=""):
        import inspect
        from agentflow_loop import mailbox_relay
        self._sig = inspect.signature(mailbox_relay.Branch._commit)
        self.body, self.committed = body, []

    def fetch(self):
        return "tip0"

    def read(self, path, tip):
        return self.body

    def _commit(self, tip, *args, **kw):
        bound = self._sig.bind(None, tip, *args, **kw)  # raises TypeError on a stale call
        contents, message = bound.arguments["contents"], bound.arguments["message"]
        self.committed.append((contents, message))
        return "sha1"

    def git(self, repo, *args):
        return 0, ""


def test_guarded_commits_with_the_current_branch_commit_signature():
    """2026-10-12: the mailbox-overflow merge changed Branch._commit to
    (tip, contents: dict, message) and this caller still passed (tip, path,
    body, message), so every claim crashed the verify lane for the fleet."""
    branch = _FakeBranch(body='{"type": "request", "id": "vr-1"}\n')
    ledger = verify_ledger.Ledger(branch)
    rec = {"type": "claim", "id": "vr-1", "install": "towera", "at": "t"}
    assert ledger._guarded([rec], lambda records: True, "verify: claim") is True
    (contents, message), = branch.committed
    assert list(contents) == [verify_ledger.REQUESTS_PATH]
    body = contents[verify_ledger.REQUESTS_PATH]
    assert body.startswith('{"type": "request", "id": "vr-1"}\n')
    assert body.endswith('"type": "claim"}\n') or '"claim"' in body.splitlines()[-1]
    assert message == "verify: claim"


def test_mark_requeued_commits_the_close_and_the_copy_in_one_push():
    """The a.3 fix's atomicity: the `requeued` close record and the
    replacement request land in the SAME commit, guarded on the original
    still being claimable - a claimed or closed request returns False and
    commits nothing."""
    branch = _FakeBranch(body='{"type": "request", "id": "vr-1",'
                              ' "requeues": 0}\n')
    ledger = verify_ledger.Ledger(branch)
    new = {"type": "request", "id": "vr-2", "requeue_of": "vr-1"}
    assert ledger.mark_requeued("vr-1", "towera", new) is True
    (contents, message), = branch.committed
    lines = contents[verify_ledger.REQUESTS_PATH].splitlines()
    assert '"type": "requeued"' in lines[-2] and '"id": "vr-1"' in lines[-2]
    assert '"type": "request"' in lines[-1] and '"id": "vr-2"' in lines[-1]
    # A second close of the same id loses the CAS: the slot already carries
    # the requeued record, so _claimable is False and nothing commits.
    branch2 = _FakeBranch(body=contents[verify_ledger.REQUESTS_PATH])
    ledger2 = verify_ledger.Ledger(branch2)
    assert ledger2.mark_requeued("vr-1", "towera", new) is False
    assert branch2.committed == []
    # And the closed original is no longer claimable/open.
    assert verify_ledger._claimable(
        verify_ledger._fold(verify_ledger.mailbox_relay.parse(
            contents[verify_ledger.REQUESTS_PATH]))["vr-1"]) is False
    assert [r["id"] for r in verify_ledger.open_requests(
        verify_ledger.mailbox_relay.parse(
            contents[verify_ledger.REQUESTS_PATH]))] == ["vr-2"]


def test_close_claimed_commits_the_result_and_the_requeue_in_one_push():
    """The cloud-orphan close (P1): the cloud-lost result and its Tower
    requeue land in the SAME guarded commit, gated on the claim still being
    unanswered. A request the cloud DID answer (a late result landed first)
    returns False and commits nothing."""
    body = ('{"type": "request", "id": "vr-1"}\n'
            '{"type": "claim", "id": "vr-1", "install": "claude-cloud"}\n')
    branch = _FakeBranch(body=body)
    ledger = verify_ledger.Ledger(branch)
    result = {"type": "result", "id": "vr-1", "install": "tower",
              "outcome": "cloud-lost", "safe": False}
    new = {"type": "request", "id": "vr-2", "requeue_of": "vr-1",
           "cloud_ok": False}
    assert ledger.close_claimed("vr-1", "tower", result, new) is True
    (contents, message), = branch.committed
    lines = contents[verify_ledger.REQUESTS_PATH].splitlines()
    assert '"type": "result"' in lines[-2] and '"cloud-lost"' in lines[-2]
    assert '"type": "request"' in lines[-1] and '"id": "vr-2"' in lines[-1]
    assert "requeues as vr-2" in message
    # A slot the cloud already answered refuses the close outright.
    answered = _FakeBranch(body=body + '{"type": "result", "id": "vr-1"}\n')
    assert verify_ledger.Ledger(answered).close_claimed(
        "vr-1", "tower", result, new) is False
    assert answered.committed == []


def test_request_cloud_ok_stamps_the_flag_and_gates_on_the_filers_allowlist():
    """--cloud-ok (P1): the stamp is additive (absent without the flag, so an
    old reader sees the same record), and the filer's own [verify.cloud]
    repos is the gate - a repo outside it is a ValueError, never a record."""
    from types import SimpleNamespace
    settings = SimpleNamespace(verify={"cloud": {"repos": ["work"]}})

    class _Ledger:
        def __init__(self):
            self.records = []

        def read(self):
            return list(self.records)

        def append(self, rec, message=""):
            self.records.append(dict(rec))

    ledger = _Ledger()
    rec = verify_ledger.request(ledger, "work", "feat@abc1234", requester="t",
                                cloud_ok=True, settings=settings)
    assert rec["cloud_ok"] is True and ledger.records == [rec]
    plain = verify_ledger.request(ledger, "work", "feat@abc1234",
                                  requester="t")
    assert "cloud_ok" not in plain          # byte-identical to the old shape
    # Outside the filer's own allowlist: refused before anything is written.
    import pytest
    with pytest.raises(ValueError):
        verify_ledger.request(_Ledger(), "other", "feat@abc1234",
                              requester="t", cloud_ok=True, settings=settings)
    # An install with no [verify.cloud] at all may stamp nothing.
    with pytest.raises(ValueError):
        verify_ledger.request(_Ledger(), "work", "feat@abc1234",
                              requester="t", cloud_ok=True,
                              settings=SimpleNamespace(verify={}))


def test_auto_stamp_cloud_ok_deliverable_b(tmp_path):
    """[verify.cloud] auto: stamps cloud_ok=True only when tier=full, repo is
    allowlisted+unprotected, and changed paths+diff pass the cloud classifier."""
    from types import SimpleNamespace
    from agentflow_loop import verify, verify_lane

    class _Ledger:
        def __init__(self, records=()):
            self.records = [dict(r) for r in records]

        def read(self):
            return list(self.records)

        def append(self, rec, message=""):
            self.records.append(dict(rec))

        def claim(self, rid, install):
            self.records.append({"type": "claim", "id": rid, "install": install,
                                 "at": "2026-01-01T00:00:00+00:00"})
            return True

    def st(*, auto=True, accept=False, repos=("work",),
           pure=("docs/**", "packages/*/agentflow_*/**.py"),
           deny=("docs/verify/*", "conftest.py", "*/conftest.py"),
           protected=()):
        return SimpleNamespace(
            verify={"accept_requests": True,
                    "cloud": {"auto": auto, "accept": accept,
                              "repos": list(repos), "pure_globs": list(pure),
                              "deny_globs": list(deny)}},
            limits=SimpleNamespace(min_free_ram_gb=4.0),
            name="tower", protected=frozenset(protected),
        )

    clean_files = ["packages/loop/agentflow_loop/clean.py"]
    clean_diff = "diff --git a/clean.py b/clean.py\n+x = 1\n"

    # auto=False: byte-identical record (no cloud_ok key)
    r_off = verify_ledger.request(_Ledger(), "work", "feat@abc1234", requester="t",
                                  settings=st(auto=False), files=clean_files, diff=clean_diff)
    assert "cloud_ok" not in r_off

    # auto=True + undeterminable paths (files=None / diff=None): no stamp
    r_unk = verify_ledger.request(_Ledger(), "work", "feat@abc1234", requester="t",
                                  settings=st(auto=True))
    assert "cloud_ok" not in r_unk

    # auto=True + ineligible tier / repo / protected / deny_glob / win token: no stamp
    for kw in (
        dict(tier="targeted", files=clean_files, diff=clean_diff),
        dict(repo="other", files=clean_files, diff=clean_diff),
        dict(settings=st(protected=("work",)), files=clean_files, diff=clean_diff),
        dict(files=["docs/verify/linux_platform_skips.txt"], diff=clean_diff),
        dict(files=["scripts/x.ps1"], diff=clean_diff),
        dict(files=clean_files, diff="+import winreg\n"),
    ):
        call = dict(repo="work", ref="feat@abc1234", requester="t", settings=st())
        call.update(kw)
        rec = verify_ledger.request(_Ledger(), **call)
        assert "cloud_ok" not in rec, kw

    # auto=True + eligible -> stamped cloud_ok=True
    ledger = _Ledger()
    r_ok = verify_ledger.request(ledger, "work", "feat@" + "b" * 40, requester="t",
                                 settings=st(auto=True, accept=False),
                                 files=clean_files, diff=clean_diff)
    assert r_ok["cloud_ok"] is True

    # Hard rule: with accept=False (and serve=False), a Windows install still
    # serves the stamped cloud_ok request as an ordinary first-claim-wins request.
    sha = "b" * 40
    rep = verify.Report(branch="feat", head=sha, safe=True)
    seams = SimpleNamespace(
        scan=lambda root: [],
        git=lambda repo, *a, **k: (0, sha),
        ledger=ledger,
        free_ram=lambda: 20.0,
        mail=lambda *a: None,
        render=verify.render,
        platform="win32",
        verify=lambda *a, **k: rep,
    )
    out = verify_lane.run_one(tmp_path, tmp_path / "sd", "tower",
                              seams=seams, settings=st(auto=True, accept=False))
    assert out is not None and out["install"] == "tower" and out["outcome"] == "safe"


class _ReqLedger:
    def __init__(self):
        self.recs = []

    def read(self):
        return list(self.recs)

    def append(self, rec, message=""):
        self.recs.append(dict(rec))


def test_request_writes_tier_mode_beside_a_readable_tier():
    led = _ReqLedger()
    sha = "a" * 40
    rec = verify_ledger.request(led, "AgentFlow", f"b@{sha}", requester="t")
    assert rec["tier"] == "full" and rec["tier_mode"] == "auto"   # old lanes: full
    rec = verify_ledger.request(led, "AgentFlow", f"b@{sha}", requester="t",
                                tier="docs")
    assert rec["tier_mode"] == "docs"
    rec = verify_ledger.request(led, "AgentFlow", f"b@{sha}", requester="t",
                                tier_mode="force-full")
    assert (rec["tier"], rec["tier_mode"]) == ("full", "force-full")
    import pytest
    with pytest.raises(ValueError):
        verify_ledger.request(led, "AgentFlow", f"b@{sha}", requester="t",
                              tier_mode="sometimes")
