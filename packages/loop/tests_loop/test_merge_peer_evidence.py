"""merge_peer_evidence: a trusted install's signed safe-merge comment stands
in for the stored verify report (ExampleScraper #22's 2026-10-10 false
deferral), never for the review. Untrusted, failed or mismatched comments count
for nothing - and no configured logins means no peer evidence at all."""

from types import SimpleNamespace

from agentflow_loop import merge_defer, merge_peer_evidence, review_step

H = "a" * 40
LINE = f"safe-merge: verified {H[:12]} - suite 1228 passed, 0 failed"
TRUSTED = frozenset({"tower-gh"})


def report(body=LINE, login="tower-gh", head=H, logins=TRUSTED, **kw):
    return merge_peer_evidence.report_from_comments(
        [body], authors=[{"login": login, "created_at": "2026-10-10T18:00:00Z"}],
        head=head, trusted_logins=logins, repo="ExampleScraper", branch="b")


def test_a_trusted_peers_comment_stands_in_for_the_stored_report():
    rep = report()
    assert rep["safe"] and rep["outcome"] == "safe" and rep["sha"] == H
    assert rep["tier"] == "peer-comment" and rep["verifier"] == "tower-gh"
    assert rep["line"] == LINE and rep["checked_at"] == "2026-10-10T18:00:00Z"
    assert rep["counts"] == {"passed": 1228, "failed": 0, "skipped": 0}


def test_a_skipped_count_is_tolerated():
    rep = report(f"safe-merge: verified {H[:12]} - suite 10 passed, 0 failed, 2 skipped")
    assert rep["counts"] == {"passed": 10, "failed": 0, "skipped": 2}


def test_a_scoped_tier_report_line_parses():
    """The lane's non-full safe-merge line spells `tier=<tier>` where the
    full line says `suite` - the peer parser accepts both (a.7's docs
    comment shape)."""
    line = (f"safe-merge: verified {H[:12]} - tier=docs "
            "uv run agentflow lint --all -> 3 passed, 0 failed, 0 skipped")
    rep = report(line)
    assert rep is not None and rep["safe"]
    assert rep["counts"]["passed"] == 3 and rep["counts"]["failed"] == 0


def test_an_untrusted_login_yields_nothing():
    assert report(login="someone-else") is None


def test_a_failed_count_is_rejected():
    assert report(f"safe-merge: verified {H[:12]} - suite 5 passed, 1 failed") is None


def test_a_sha_prefix_shorter_than_seven_is_rejected():
    assert report("safe-merge: verified abc123 - suite 5 passed, 0 failed") is None


def test_a_sha_that_is_not_the_head_is_rejected():
    assert report(f"safe-merge: verified {'b' * 12} - suite 5 passed, 0 failed") is None


def test_no_trusted_logins_means_no_peer_evidence():
    assert report(logins=frozenset()) is None
    assert merge_peer_evidence.trusted_logins(SimpleNamespace()) == frozenset()
    assert merge_peer_evidence.trusted_logins(None) == frozenset()


def test_trusted_logins_read_the_accounts_sub_tables():
    st = SimpleNamespace(accounts={"claude": {"github": "tower-gh"},
                                   "devin": {"gh_user": "laptop-gh"}})
    assert merge_peer_evidence.trusted_logins(st) == {"tower-gh", "laptop-gh"}


def test_the_peer_report_never_vouches_for_itself():
    rep = report()
    verdict = {"source": "peer-comment", "login": rep["verifier"],
               "sha": rep["sha"], "verdict": "MERGE"}
    assert not review_step.merge_eligible(rep, verdict, trusted_logins=TRUSTED)


def _gathered_peer_facts(tmp_path, **kw):
    """gather_facts over a PR carrying only a trusted peer's signed comment."""
    st = SimpleNamespace(state_dir=tmp_path, reviews=tmp_path / "r",
                         accounts={"claude": {"github": "tower-gh"}})
    view = {"mergeable": "MERGEABLE", "isDraft": False, "baseRefName": "main",
            "files": [], "comments": [{"body": LINE,
                                       "author": {"login": "tower-gh"},
                                       "createdAt": "2026-10-10T18:00:00Z"}]}
    sm = SimpleNamespace(diff=lambda n: "", sleep=lambda s: None,
                         git=lambda *a: (0, ""))
    return merge_defer.gather_facts(
        view, repo="ExampleScraper", actor="devin-overseer",
        expected_base="main", n=22, branch="b", head=H, settings=st,
        seams=sm, slug="o/x", repo_root=tmp_path, **kw)


def _reviewed(tmp_path):
    review_step.save_verdict(tmp_path / "r", "ExampleScraper", "b", H,
                             {"verdict": "MERGE", "sha": H})


def test_gather_facts_reads_a_peer_comment_into_the_report_only(tmp_path):
    """The ExampleScraper #22 shape: no stored report here, but a trusted
    install's signed comment on the PR supplies it. The PR defers until a
    reviewer's verdict is on record, then the gate passes (the builder is
    someone other than the verifier)."""
    facts = _gathered_peer_facts(tmp_path, builder="some-other-actor")
    assert facts.report["tier"] == "peer-comment"
    assert facts.verdict is None
    assert facts.report["verifier_account"] == "claude"
    assert facts.trusted_logins == frozenset({"tower-gh"})
    assert facts.mergeable_source is None
    assert "no stored review verdict" in merge_defer.defer_reason(facts)
    _reviewed(tmp_path)
    assert merge_defer.defer_reason(
        _gathered_peer_facts(tmp_path, builder="some-other-actor")) is None


def test_peer_evidence_still_defers_without_a_separate_builder(tmp_path):
    """The builder != verifier rule bites on the peer-comment path: the same
    signed comment defers when the builder is unknown or is the verifier,
    even with a review on record."""
    _reviewed(tmp_path)
    unknown = _gathered_peer_facts(tmp_path)                 # builder=None
    assert unknown.report["tier"] == "peer-comment"
    assert "builder unknown" in merge_defer.defer_reason(unknown)
    same = _gathered_peer_facts(tmp_path, builder="tower-gh")
    assert "verifier is the builder" in merge_defer.defer_reason(same)


def test_a_deferral_on_peer_evidence_states_its_source():
    """Any reason that still defers names where the evidence came from - the
    posted needs-robert note and the CLI line carry the one evidence clause."""
    facts = merge_defer.MergeFacts(
        repo="r", actor="devin-overseer", is_draft=False, base="main",
        expected_base="main", mergeable="UNKNOWN", head=H,
        verified_sha=H[:12], files=[], diff="",
        comment_bodies=[LINE],
        report={"tier": "peer-comment", "verifier": "tower-gh", "safe": True,
                "sha": H},
        verdict={"source": "peer-comment", "login": "tower-gh", "sha": H},
        trusted_logins=TRUSTED,
        lookup_errors=[], branch="b")
    reason = merge_defer.defer_reason(facts)
    assert "evidence: peer-comment from tower-gh" in reason
