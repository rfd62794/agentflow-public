"""A merge needs BOTH a safe verify record AND a reviewer's verdict at the head.

Test evidence of any source - this install's `agentflow verify`, the verify
lane, a peer's safe-merge line, a shared-ledger result - is never the review.
Fake gh/git throughout; no network.
"""

import argparse
import json
from types import SimpleNamespace

import pytest

from agentflow_loop import (cli_registry, merge_defer, merge_ready, merge_review,
                            review_step, safe_merge)

H = "a" * 40
H2 = "c" * 40
LINE = f"safe-merge: verified {H[:12]} - suite 12 passed, 0 failed"
VERDICT = f"VERDICT: MERGE @ {H}"
WHO = f"reviewer: subagent, sonnet, parent robert-claude-laptop, head {H}"
REVIEW = f"{LINE}\n{VERDICT}\n{WHO}"


def settings(tmp_path):
    return SimpleNamespace(state_dir=tmp_path / "state", reviews=tmp_path / "reviews",
                           accounts={"claude": {"github": "gh-user"}})


def comment(body, login="gh-user"):
    return {"body": body, "author": {"login": login}, "createdAt": "2026-01-01T00:00:00Z"}


def local_evidence(st, repo="Agents"):
    d = st.state_dir / "evidence"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{repo}__{H[:12]}.json").write_text(json.dumps({
        "repo": repo, "branch": "b", "head": H, "base": "b" * 40, "merged_tree": "t" * 40,
        "by": "devin", "lint": None, "scope": "full", "at": "2026-01-01T00:00:00+00:00",
        "suite": {"passed": 9, "failed": 0, "cmd": "uv run pytest"}}), encoding="utf-8")


def ledger():
    """A ledger result counts only when the install it names signed it
    (verify_result_sig), so `tower` signs with the test key directory."""
    from tests_loop.test_merge_defer import _sign
    result = {"type": "result", "id": "v", "install": "tower", "repo": "Agents", "sha": H,
              "safe": True, "outcome": "safe", "line": LINE, "platform": "win32",
              "counts": {"passed": 3, "failed": 0}, "at": "2026-01-01T01:00:00+00:00"}
    return SimpleNamespace(read=lambda: [
        {"type": "request", "id": "v", "repo": "Agents", "branch": "b", "sha": H,
         "requester": "devin", "requested_at": "2026-01-01T00:00:00+00:00"},
        _sign(result)])


def facts_for(tmp_path, st, comments=(), seam_ledger=None, builder="builder-x"):
    view = {"mergeable": "MERGEABLE", "isDraft": False, "baseRefName": "main",
            "files": [], "comments": list(comments)}
    sm = SimpleNamespace(diff=lambda n, slug=None: "", sleep=lambda s: None,
                         git=lambda *a: (0, ""), ledger=seam_ledger)
    return merge_defer.gather_facts(
        view, repo="Agents", actor="devin-overseer", expected_base="main", n=1,
        branch="b", head=H, settings=st, seams=sm, slug="o/x", repo_root=tmp_path,
        builder=builder)


# --- test evidence is never the review ---------------------------------------


@pytest.mark.parametrize("source", ["local", "peer", "ledger"])
def test_a_test_result_alone_never_satisfies_the_review(tmp_path, source, monkeypatch):
    st = settings(tmp_path)
    if source == "local":
        local_evidence(st)
    if source == "ledger":
        # signatures are checked against the test key directory, and the builder
        # must be one a single install speaks for (devin) for a ledger result to count
        from agentflow_loop import verify_result_sig
        from tests_loop.test_merge_defer import _keys
        monkeypatch.setattr(verify_result_sig, "identity_root",
                            lambda seams=None: _keys()[1])
    facts = facts_for(tmp_path, st,
                      comments=[comment(LINE)] if source == "peer" else [],
                      seam_ledger=ledger() if source == "ledger" else None,
                      builder="devin" if source == "ledger" else "builder-x")
    assert facts.report["safe"], "the test result still serves as the verify record"
    assert facts.verdict is None
    assert "no stored review verdict" in merge_defer.defer_reason(facts)


@pytest.mark.parametrize("source", ["peer-comment", "ledger", "independent-verify",
                                    "verify-lane"])
def test_merge_eligible_refuses_every_test_sourced_verdict(source):
    verdict = {"source": source, "sha": H, "login": "gh-user", "verifier": "tower",
               "requester": "devin", "verdict": "MERGE"}
    assert not review_step.merge_eligible({"safe": True, "sha": H}, verdict,
                                          trusted_logins={"gh-user"})


# --- what does count --------------------------------------------------------


@pytest.mark.parametrize("verdict", ["MERGE", "MERGE_WITH_NITS"])
def test_a_stored_review_verdict_plus_a_verify_record_passes(tmp_path, verdict):
    st = settings(tmp_path)
    local_evidence(st)
    review_step.save_verdict(st.reviews, "Agents", "b", H, {"verdict": verdict, "sha": H})
    assert merge_defer.defer_reason(facts_for(tmp_path, st)) is None


def test_a_trusted_review_comment_naming_the_head_passes(tmp_path):
    st = settings(tmp_path)
    facts = facts_for(tmp_path, st, comments=[comment(REVIEW)])
    assert facts.verdict["source"] == "review-comment"
    assert merge_defer.defer_reason(facts) is None


@pytest.mark.parametrize("who", [
    "subagent, sonnet, parent builder-x",
    "subagent, sonnet, parent=Builder-X",
    "subagent-of-builder_x",
])
def test_the_builders_overseer_may_have_its_own_subagent_review(tmp_path, who):
    # own subagents are unique entities (COLLABORATION.md 3c, 2026-12-12)
    st = settings(tmp_path)
    local_evidence(st)
    facts = facts_for(tmp_path, st, comments=[comment(f"{VERDICT}\nreviewer: {who}, head {H}")])
    assert facts.verdict["source"] == "review-comment"
    assert merge_defer.defer_reason(facts) is None


@pytest.mark.parametrize("body,login", [
    (REVIEW, "stranger"),                                        # untrusted author
    (f"VERDICT: MERGE @ {H2}\nreviewer: subagent, sonnet, head {H2}", "gh-user"),  # other head
    (f"{REVIEW}\nnot CHANGES-NEEDED?", "gh-user"),
    (f"{VERDICT}\nreviewer: builder-x, head {H}", "gh-user"),          # the builder itself
    (f"{VERDICT}\nreviewer: Builder_X, sonnet, head {H}", "gh-user"),
    # 1: the name-and-head line alone is not an approval, least of all on a rejection
    (f"{LINE}\n{WHO}", "gh-user"),
    (f"I reject this: the gate is open.\n{WHO}", "gh-user"),
    (f"VERDICT: REJECT @ {H}\n{WHO}", "gh-user"),
    (VERDICT, "gh-user"),                                       # no reviewer named
    (f"VERDICT: MERGE\n{WHO}", "gh-user"),                     # verdict names no head
    (f"VERDICT: MERGE @ {H[:12]}\n{WHO}", "gh-user"),          # not the exact head
    (f"VERDICT: MERGE @ {H} once the tests pass\n{WHO}", "gh-user"),
    (f"Verdict: pending\n{REVIEW}", "gh-user"),                # two verdicts disagree
    (f"VERDICT: MERGE @ {H2}\n{REVIEW}", "gh-user"),
    # 2: fenced, quoted and hidden text is never an approval
    (f"post this when done:\n```\n{REVIEW}\n```", "gh-user"),
    (f"~~~text\n{REVIEW}\n~~~", "gh-user"),
    (f"````\n```\n{REVIEW}\n```\n````", "gh-user"),
    (f"```\n    ```\n{REVIEW}", "gh-user"),                   # never closed
    (f"> {VERDICT}\n> {WHO}", "gh-user"),
    (f"> they wrote\n{VERDICT}\n{WHO}", "gh-user"),           # lazy quote continuation
    (f"    {VERDICT}\n    {WHO}", "gh-user"),
    (f"<!--\n{REVIEW}\n-->", "gh-user"),
    (f"<pre>\n{REVIEW}\n</pre>", "gh-user"),
    (f"`\n{REVIEW}\n`", "gh-user"),
])
def test_a_review_comment_that_does_not_qualify_defers(tmp_path, body, login):
    st = settings(tmp_path)
    local_evidence(st)
    assert merge_defer.defer_reason(
        facts_for(tmp_path, st, comments=[comment(body, login)]))


@pytest.mark.parametrize("body", [
    f"CHANGES-NEEDED at {H[:12]}: the gate is open",
    f"**Verdict: CHANGES-NEEDED** head {H}",
    f"reviewer: subagent, haiku, CHANGES-NEEDED, head {H}",
    # 3: ordinary phrasings
    f"CHANGES NEEDED at {H[:12]}",
    f"Changes requested on {H}",
    f"Requesting changes at {H}",
    f"{H[:8]} needs changes before this goes in",
    f"This requires more changes ({H})",
    f"Independent review result: CHANGES-NEEDED for {H}",
    f"1. **CHANGES** **NEEDED** @ {H}",
    f"Do not merge {H}.",
    f"{H} is not safe to merge",
    f"{H}: not approved",
    f"VERDICT: REJECT @ {H}",
    f"Final verdict: BLOCKED ({H})",
])
def test_changes_needed_at_the_head_holds_over_any_approval(tmp_path, body):
    st = settings(tmp_path)
    local_evidence(st)
    review_step.save_verdict(st.reviews, "Agents", "b", H, {"verdict": "MERGE", "sha": H})
    facts = facts_for(tmp_path, st, comments=[comment(REVIEW), comment(body)])
    assert "CHANGES-NEEDED" in merge_defer.defer_reason(facts)


FOOTER = "\U0001F916 Generated with [Claude Code](https://claude.com/claude-code)"


@pytest.mark.parametrize("body", [
    REVIEW,
    f"{VERDICT}\n{WHO}",
    f"{REVIEW}\n\n{FOOTER}\n",
    f"VERDICT: MERGE_WITH_NITS @ {H}\r\n\r\n{WHO}\r\n",
    f"safe-merge: verified {H[:7]} - tier=docs uv run agentflow lint --all -> "
    f"3 passed, 0 failed, 0 skipped\nVERDICT: APPROVED @ {H}\n{WHO}",
])
def test_a_comment_that_is_only_the_approval_lines_approves(tmp_path, body):
    st = settings(tmp_path)
    local_evidence(st)
    assert merge_defer.defer_reason(facts_for(tmp_path, st, comments=[comment(body)])) is None


@pytest.mark.parametrize("body", [
    f"{REVIEW}\nLooks good.",                                  # anything else at all
    f"**VERDICT: MERGE** @ {H}\n{WHO}",
    f"{REVIEW}\n{VERDICT}",
    f"{VERDICT}\n{WHO}\n{WHO}",
    f"safe-merge: verified {H2[:12]} - suite 1 passed, 0 failed\n{VERDICT}\n{WHO}",
    # the reviewer's cases: a template quoted in a rejection, spans, link definitions
    f"I will not sign this off. The format would be:\n{VERDICT}\n{WHO}",
    f"``\n{VERDICT}\n{WHO}\n``",
    f"[//]: # (\n{VERDICT}\n{WHO}\n)",
    f"[x]: http://e \"\n{VERDICT}\n{WHO}\n\"",
])
def test_a_comment_holding_anything_more_is_not_an_approval(tmp_path, body):
    st = settings(tmp_path)
    local_evidence(st)
    assert merge_defer.defer_reason(facts_for(tmp_path, st, comments=[comment(body)]))


@pytest.mark.parametrize("body", [
    "Verdict - REJECT",
    f"REJECTED at {H[:7]}",
    "This should not be merged.",
    "CHANGES-NEEDED: the gate is still open",
    "I withdraw my approval",
    "please hold this one",
    f"send-back: rework needed (no note)\n\nPosted by `agentflow watch` (the PR pane).",
])
@pytest.mark.parametrize("approved_by", ["comment", "stored"])
def test_a_newer_trusted_rejection_holds_with_or_without_a_sha(tmp_path, body, approved_by):
    st = settings(tmp_path)
    local_evidence(st)
    later = {**comment(body), "createdAt": "2026-01-02T00:00:00Z"}
    comments = [comment(REVIEW), later]
    if approved_by == "stored":
        review_step.save_verdict(st.reviews, "Agents", "b", H,
                                 {"verdict": "MERGE", "sha": H,
                                  "reviewed_at": "2026-01-01T12:00:00+00:00"})
        comments = [later]
    assert "CHANGES-NEEDED" in merge_defer.defer_reason(
        facts_for(tmp_path, st, comments=comments))


def test_an_older_shaless_rejection_is_superseded_by_a_later_approval(tmp_path):
    st = settings(tmp_path)
    local_evidence(st)
    old = comment("VERDICT: CHANGES-NEEDED, see above")
    assert merge_defer.defer_reason(
        facts_for(tmp_path, st, comments=[old, comment(REVIEW)])) is None
    review_step.save_verdict(st.reviews, "Agents", "b", H,
                             {"verdict": "MERGE", "sha": H,
                              "reviewed_at": "2026-01-01T12:00:00+00:00"})
    assert merge_defer.defer_reason(facts_for(tmp_path, st, comments=[old])) is None


@pytest.mark.parametrize("body", [
    LINE,
    f"{LINE}\n\nPosted by `agentflow merge-ready` (merged-tree run on this install).",
    f"verify b @ {H[:7]} merged onto main @ 1234567\n  integrity: no findings\n{LINE}",
    f'{{"evidence_ref": "Agents__{H[:12]}", "outcome": "safe", "safe": true}}',
    f"#1 at {H[:7]} verified on the laptop: {LINE}",
    "nice cleanup, thanks",
])
def test_test_records_and_chatter_after_an_approval_do_not_hold(tmp_path, body):
    st = settings(tmp_path)
    local_evidence(st)
    assert merge_defer.defer_reason(
        facts_for(tmp_path, st, comments=[comment(REVIEW), comment(body)])) is None


def test_the_tools_own_defer_note_is_not_a_hold(tmp_path):
    st = settings(tmp_path)
    local_evidence(st)
    note = (f"needs-robert: {merge_review.CHANGES_NEEDED} {H}\n\n"
            f"{merge_defer.TOOL_MARK} as devin-overseer.\n")
    assert merge_defer.defer_reason(
        facts_for(tmp_path, st, comments=[comment(note), comment(REVIEW)])) is None


def test_changes_needed_for_an_older_head_does_not_hold(tmp_path):
    st = settings(tmp_path)
    local_evidence(st)
    facts = facts_for(tmp_path, st,
                      comments=[comment(f"CHANGES-NEEDED at {H2}"), comment(REVIEW)])
    assert merge_defer.defer_reason(facts) is None


PROSE_APPROVAL = f"APPROVED at {H}: looks good, ready to merge, no changes needed."


def _stored(st, verdict="MERGE_WITH_NITS", at="2026-01-01T12:00:00+00:00"):
    review_step.save_verdict(st.reviews, "Agents", "b", H,
                             {"verdict": verdict, "sha": H, "reviewed_at": at,
                              "reviewer": "subagent, sonnet, parent robert-claude-laptop"})


def test_a_prose_approval_older_than_the_stored_verdict_does_not_hold(tmp_path):
    st = settings(tmp_path)
    local_evidence(st)
    _stored(st)
    facts = facts_for(tmp_path, st, comments=[comment(PROSE_APPROVAL)])
    assert merge_defer.defer_reason(facts) is None


def test_an_explicit_changes_needed_comment_newer_than_the_stored_verdict_holds(tmp_path):
    st = settings(tmp_path)
    local_evidence(st)
    _stored(st)
    later = {**comment(f"VERDICT: CHANGES-NEEDED @ {H}"), "createdAt": "2026-01-02T00:00:00Z"}
    assert "CHANGES-NEEDED" in merge_defer.defer_reason(facts_for(tmp_path, st, comments=[later]))


def test_an_untrusted_authors_rejection_still_holds_over_a_stored_verdict(tmp_path):
    st = settings(tmp_path)
    local_evidence(st)
    _stored(st)
    facts = facts_for(tmp_path, st, comments=[comment(PROSE_APPROVAL, "stranger")])
    assert "CHANGES-NEEDED" in merge_defer.defer_reason(facts)


def test_a_stored_needs_changes_still_holds(tmp_path):
    st = settings(tmp_path)
    local_evidence(st)
    _stored(st, "NEEDS_CHANGES")
    assert "CHANGES-NEEDED" in merge_defer.defer_reason(facts_for(tmp_path, st))


def test_a_trusted_mention_older_than_a_later_strict_approval_does_not_hold(tmp_path):
    st = settings(tmp_path)
    local_evidence(st)
    older = comment(f"VERDICT: CHANGES-NEEDED @ {H}")
    assert merge_defer.defer_reason(
        facts_for(tmp_path, st, comments=[older, comment(REVIEW)])) is None


# --- the sweep, the pane's merge, the bare-branch merge ----------------------


def sweep_seams(tmp_path, st, comments=()):
    calls, verified = [], []

    def gh(*args):
        calls.append(args)
        if args[:2] == ("pr", "list"):
            return json.dumps([{"number": 1, "title": "t", "headRefName": "b",
                                "headRefOid": H, "baseRefName": "main", "isDraft": False}])
        if args[:2] == ("pr", "view"):
            return json.dumps({"files": [], "comments": list(comments), "headRefOid": H})
        return ""

    def verify(branch, base):
        verified.append(branch)
        return SimpleNamespace(safe=True, head=H, line=LINE, reasons=[])

    return SimpleNamespace(
        gh=gh, verify=verify, diff=lambda n: "", directive_status=lambda b: None,
        review_hold=lambda branch, head, view: merge_review.review_hold(
            st, tmp_path, branch, head, view)), calls, verified


def merges(calls):
    return [c for c in calls if c[:2] == ("pr", "merge")]


@pytest.mark.parametrize("apply", [False, True])
def test_the_sweep_holds_an_unreviewed_pr_without_running_the_suite(tmp_path, apply):
    seams, calls, verified = sweep_seams(tmp_path, settings(tmp_path),
                                         comments=[comment(LINE)])
    out = merge_ready.sweep(tmp_path, slug="o/x", apply=apply, seams=seams)
    assert out[0].action == "held" and "review" in out[0].detail
    assert not verified and not merges(calls)


def test_the_sweep_merges_a_reviewed_pr(tmp_path):
    st = settings(tmp_path)
    seams, calls, _ = sweep_seams(tmp_path, st, comments=[comment(REVIEW)])
    assert merge_ready.sweep(tmp_path, slug="o/x", apply=True,
                             seams=seams)[0].action == "merged"
    assert merges(calls)


def test_merge_one_refuses_by_itself_and_without_a_review_source(tmp_path):
    seams, calls, _ = sweep_seams(tmp_path, settings(tmp_path))
    rep = SimpleNamespace(line=LINE)
    pr = {"number": 1, "title": "t", "headRefName": "b"}
    assert merge_ready.merge_one(seams, "o/x", pr, rep, head=H).action == "held"
    del seams.review_hold
    assert merge_ready.merge_one(seams, "o/x", pr, rep, head=H).action == "held"
    assert not merges(calls)


@pytest.mark.parametrize("apply", [False, True])
def test_a_bare_branch_needs_a_stored_review_at_the_verified_head(tmp_path, apply):
    st = settings(tmp_path)
    pushed = []

    def git(repo, *a, env=None):
        if a[:1] == ("push",):
            pushed.append(a)
        return 0, ""

    seams = SimpleNamespace(
        git=git, gh=lambda *a: "", remotes=lambda: {},
        verify=lambda branch, base, remote="origin", fetch=True: SimpleNamespace(
            safe=True, head=H, base_sha="b" * 40, line=LINE, reasons=[]))
    out = safe_merge.merge(tmp_path, ["feature/x"], apply=apply, base="main", slug="o/x",
                           settings=st, seams=seams, actor="devin-overseer")
    assert out[0].action == "deferred" and "review" in out[0].detail
    assert not pushed


# --- recording a review by hand ----------------------------------------------


def record(tmp_path, st, *, head=H, current=H, verdict="MERGE", reviewer="subagent-sonnet",
           actor="robert-claude-laptop", builder="builder-x", env=None):
    view = {"headRefOid": current, "headRefName": "b", "state": "OPEN",
            "author": {"login": builder}}
    return merge_review.record(
        st, tmp_path, 7, head=head, verdict=verdict, reviewer=reviewer, actor=actor,
        env=env or {}, pr_view=lambda root, n: (view, None))


def test_a_recorded_review_is_the_stored_verdict_the_gate_reads(tmp_path):
    st = settings(tmp_path)
    local_evidence(st, repo=tmp_path.name)
    ok, _ = record(tmp_path, st)
    assert ok
    saved = review_step.stored_verdict(st.reviews, tmp_path.name, "b", H)
    assert saved["verdict"] == "MERGE" and saved["reviewer"] == "subagent-sonnet"
    assert saved["recorded_by"] == "robert-claude-laptop" and saved["sha"] == H
    assert merge_review.review_hold(st, tmp_path, "b", H, {"comments": []}) is None


@pytest.mark.parametrize("over", [
    dict(env={"AGENTFLOW_DISPATCHED": "1"}),
    dict(head=H[:12]),
    dict(current=H2),
    dict(reviewer="  "),
    dict(verdict="LGTM"),
    dict(actor="unknown"),
    dict(reviewer="builder-x"),                            # the builder reviews itself
    dict(reviewer="builder-x", actor="builder-x"),
    dict(reviewer="Builder_X, sonnet", actor="builder-x"),
    dict(reviewer="devin", actor="builder-x"),             # not a subagent: another records
])
def test_record_refuses(tmp_path, over):
    st = settings(tmp_path)
    ok, why = record(tmp_path, st, **over)
    assert not ok and why
    assert not st.reviews.exists()


def test_record_never_overwrites_changes_needed_at_the_same_head(tmp_path):
    st = settings(tmp_path)
    assert record(tmp_path, st, verdict="CHANGES-NEEDED")[0]
    ok, why = record(tmp_path, st)
    assert not ok and "CHANGES-NEEDED" in why
    assert review_step.stored_verdict(
        st.reviews, tmp_path.name, "b", H)["verdict"] == "NEEDS_CHANGES"


def test_the_review_record_verb_is_registered_and_requires_every_argument():
    mod = cli_registry.load("review-record")
    ap = argparse.ArgumentParser(prog="agentflow")
    mod.add_parser(ap.add_subparsers(dest="cmd", required=True))
    argv = ["review-record", "AgentFlow", "7", "--head", H, "--verdict", "MERGE",
            "--reviewer", "subagent-haiku"]
    args = ap.parse_args(argv)
    assert (args.repo, args.pr, args.head) == ("AgentFlow", 7, H)
    for missing in ("--head", "--verdict", "--reviewer"):
        i = argv.index(missing)
        with pytest.raises(SystemExit):
            ap.parse_args(argv[:i] + argv[i + 2:])


@pytest.mark.parametrize("reviewer", [
    "subagent-sonnet", "subagent, haiku, parent builder-x", "subagent-of-builder-x"])
def test_the_builders_overseer_records_its_own_subagents_review(tmp_path, reviewer):
    st = settings(tmp_path)
    local_evidence(st, repo=tmp_path.name)
    ok, why = record(tmp_path, st, reviewer=reviewer, actor="builder-x")
    assert ok, why
    saved = review_step.stored_verdict(st.reviews, tmp_path.name, "b", H)
    assert saved["recorded_by"] == "builder-x" and saved["reviewer"] == reviewer
    assert merge_review.review_hold(st, tmp_path, "b", H, {"comments": []}) is None
