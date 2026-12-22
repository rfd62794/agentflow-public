"""The independence rule (item 4): the verify lane stands in as the
independent verifier only when ALL of - the author is an overseer actor
declared in docs/identity/*.actors, the report is a lane report (never a
peer-comment or session record), and report.sha == the PR head. Everything
ambiguous refuses - including every existing merge_defer gate, exercised
end-to-end here."""

from types import SimpleNamespace

from agentflow_loop import main_red_independence as indep
from agentflow_loop.merge_defer import MergeFacts, defer_reason

HEAD = "f" * 40


def _actors_root(tmp_path):
    (tmp_path / "docs" / "identity").mkdir(parents=True, exist_ok=True)
    (tmp_path / "docs" / "identity" / "now.actors").write_text(
        "devin-now-overseer\nclaude-now\n", encoding="utf-8")
    return tmp_path


def _lane_report(safe=True, sha=HEAD, **extra):
    rep = {"repo": "Repo", "branch": "directive/fix", "sha": sha,
           "outcome": "safe" if safe else "not_safe", "safe": safe,
           "reasons": [] if safe else ["1 failed"], "line": "x",
           "checked_at": "2026-10-17T10:00:00", "tier": "full"}
    rep.update(extra)
    return rep


def test_overseer_author_and_a_pinned_lane_report_is_independent(tmp_path):
    assert indep.independent("devin-now-overseer", _lane_report(), HEAD,
                             repo_root=_actors_root(tmp_path)) is True


def test_a_non_overseer_author_is_never_independent(tmp_path):
    for author in ("claude-now", "devin-now", "verify-now", None, ""):
        assert indep.independent(author, _lane_report(), HEAD,
                                 repo_root=_actors_root(tmp_path)) is False


def test_an_undeclared_overseer_name_is_never_independent(tmp_path):
    # an `overseer` token alone is not enough - the name must be declared
    assert indep.independent("some-overseer", _lane_report(), HEAD,
                             repo_root=_actors_root(tmp_path)) is False
    # and substring shape is refused too: no bare "overseer" token match
    assert indep.independent("bossoverseer", _lane_report(), HEAD,
                             repo_root=_actors_root(tmp_path)) is False


def test_a_report_for_a_different_sha_is_never_independent(tmp_path):
    assert indep.independent("devin-now-overseer",
                             _lane_report(sha="e" * 40), HEAD,
                             repo_root=_actors_root(tmp_path)) is False
    assert indep.independent("devin-now-overseer", _lane_report(), "",
                             repo_root=_actors_root(tmp_path)) is False


def test_a_peer_comment_report_is_never_independent(tmp_path):
    rep = _lane_report(tier="peer-comment", verifier="claude-cloud")
    assert indep.independent("devin-now-overseer", rep, HEAD,
                             repo_root=_actors_root(tmp_path)) is False


def test_an_author_session_record_is_never_independent(tmp_path):
    # a record a session produced names its actor - that is the author's own
    # session, not the lane
    rep = _lane_report(verifier="devin-now-overseer")
    assert indep.independent("devin-now-overseer", rep, HEAD,
                             repo_root=_actors_root(tmp_path)) is False


def test_an_unsafe_report_can_never_synthesize_a_verdict(tmp_path):
    assert indep.lane_verdict("devin-now-overseer", _lane_report(safe=False),
                              HEAD, repo_root=_actors_root(tmp_path)) is None


def test_lane_verdict_names_its_source(tmp_path):
    verdict = indep.lane_verdict("devin-now-overseer", _lane_report(), HEAD,
                                 repo_root=_actors_root(tmp_path))
    assert verdict is not None and verdict["verdict"] == "MERGE"
    assert verdict["source"] == "verify-lane" and verdict["sha"] == HEAD


def _text_with_log(entries):
    lines = "\n".join(f"- {e}" for e in entries)
    return f"# X\n\n<!-- queue:start -->\n**Status log**\n{lines}\n<!-- queue:end -->\n"


def test_author_for_reads_the_creation_actor():
    text = _text_with_log(
        ["2026-10-16 09:00 · devin-home-overseer · none → Draft — drafted",
         "2026-10-16 09:05 · robert · Draft → Queued"])
    seam = lambda branch: SimpleNamespace(text=text)
    assert indep.author_for("directive/x", seam) == "devin-home-overseer"


def test_author_for_reads_the_dispatched_worker_not_the_filer():
    text = _text_with_log(
        ["2026-10-16 09:00 · devin-home-overseer (delegated) · none → Draft",
         "2026-10-16 09:05 · dispatcher · Approved → In progress — "
         "dispatched devin on towera in C:\\\\ws"])
    seam = lambda branch: SimpleNamespace(text=text)
    assert indep.author_for("directive/x", seam) == "devin-towera"


def test_author_for_is_empty_on_ambiguity():
    assert indep.author_for("feature/x", None) == ""
    assert indep.author_for("directive/x",
                            lambda b: SimpleNamespace(text="no log")) == ""


def _facts(**kw):
    base = dict(actor="devin-overseer", repo="Repo",
                branch="directive/x", base="main", head=HEAD,
                verified_sha=HEAD, files=[], diff="",
                comment_bodies=[], mergeable="MERGEABLE", is_draft=False,
                expected_base="main", report=_lane_report(), verdict=None,
                lookup_errors=[], directive_status=None, trusted_logins=())
    base.update(kw)
    return MergeFacts(**base)


def _overseer_directive_status():
    text = _text_with_log(
        ["2026-10-16 09:00 · devin-home-overseer · none → Draft — drafted",
         "2026-10-16 09:05 · robert · Draft → Queued"])
    return lambda branch: SimpleNamespace(text=text)


def test_every_section_3_gate_still_blocks_without_a_verdict():
    # the relaxation opens nothing else: each existing gate still answers
    # with its own defer reason, verdict absent throughout
    assert defer_reason(_facts()) == "no stored review verdict for this head"


def test_section_3_gate_draft_still_blocks():
    assert defer_reason(_facts(is_draft=True)) == "draft PR"


def test_section_3_gate_moved_head_still_blocks():
    assert defer_reason(_facts(verified_sha="e" * 40)) \
        == "verified sha " + "e" * 40 + " is not the current head"


def test_section_3_gate_needs_robert_still_blocks():
    assert defer_reason(_facts(comment_bodies=["needs-robert: look"])) \
        == "a needs-robert: comment"


def test_section_3_gate_mergeable_still_blocks():
    assert defer_reason(_facts(mergeable="CONFLICTING")) \
        == "gh reports mergeable=CONFLICTING, not MERGEABLE"


def test_section_3_gate_missing_report_still_blocks():
    assert defer_reason(_facts(report=None)) \
        == "no stored verify report for this head"


def test_section_3_gate_unsafe_report_still_blocks():
    assert defer_reason(_facts(report=_lane_report(safe=False))) \
        == "the stored verify report is not safe"


def test_section_3_gate_actor_refusal_still_blocks():
    assert defer_reason(_facts(actor="dispatched")) \
        == "actor dispatched - only a named interactive or delegated actor merges"


def test_section_3_gate_wrong_base_still_blocks():
    assert defer_reason(_facts(base="release")) \
        == "based on release, not main"


def test_section_3_gate_blog_path_still_blocks():
    assert defer_reason(_facts(files=["blog/post.md"])) \
        == "touches blog publishing - Robert publishes himself"


def test_section_3_gate_deploy_paths_still_block():
    facts = _facts(files=["deploy/prod.tf"])
    reason = defer_reason(facts)
    assert reason is not None and reason.startswith("touches deploy/publish")


def test_section_3_gate_secrets_file_still_blocks():
    assert defer_reason(_facts(files=[".env"])) == "changes a secrets file: .env"
    # token-shaped per the anchored regex (PR #867): a real-length ghp_ id.
    assert defer_reason(_facts(diff="+ghp_" + "aB3xY7" * 4 + "\n")) \
        == "secrets-looking added line (token-shaped string)"


def test_section_3_gate_lookup_errors_still_block():
    assert defer_reason(_facts(verdict={"verdict": "MERGE"},
                               lookup_errors=["gh pr view"])) \
        == "lookup(s) failed: gh pr view"


def test_the_independence_relaxation_accepts_an_overseer_authored_pr(tmp_path):
    # the one relaxation: overseer author + safe lane report on the pinned
    # head -> the lane verdict substitutes, defer clears. The actor set the
    # directive's creation log carries resolves through the real
    # docs/identity/*.actors of this checkout (lane_verdict's own default).
    verdict = indep.lane_verdict(
        indep.author_for("directive/x", _overseer_directive_status()),
        _lane_report(), HEAD)
    assert verdict is not None


def test_a_non_overseer_author_stays_deferred():
    text = _text_with_log(
        ["2026-10-16 09:00 · claude-towera · none → Draft",
         "2026-10-16 09:05 · robert · Draft → Queued"])
    seam = lambda branch: SimpleNamespace(text=text)
    assert defer_reason(_facts(directive_status=seam)) \
        == "no stored review verdict for this head"


def test_an_overseer_author_with_a_mismatched_report_sha_stays_deferred():
    facts = _facts(directive_status=_overseer_directive_status(),
                   report=_lane_report(sha="e" * 40))
    assert defer_reason(facts) == "no stored review verdict for this head"
