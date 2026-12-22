"""agentflow merge: one gated verified merge - fake gh/git/verify/publish/mark_done.

No network, no real git: every effect runs through the seams namespace, the same
style as test_merge_ready.py's and test_rfd_publish.py's fixtures.
"""

import json
from types import SimpleNamespace

import pytest

from agentflow_loop import cli, merge_ready, review_step, safe_merge, verify_lane

SLUG = "o/Repo"
H = "a" * 40
H2 = "c" * 40
B = "b" * 40


def settings(tmp_path):
    return SimpleNamespace(state_dir=tmp_path / "state",
                           reviews=tmp_path / "state" / "reviews")


def view(n, title=None, branch=None, head=H, base="main", draft=False,
         comments=(), files=(), mergeable="MERGEABLE", author=None):
    return {"number": n, "title": title or f"PR {n}", "headRefName": branch or f"b{n}",
            "headRefOid": head, "baseRefName": base, "isDraft": draft,
            "comments": list(comments), "files": [{"path": f} for f in files],
            "mergeable": mergeable, "author": {"login": author}}


def seams(tmp_path, *, views=None, prs=None, verdicts=None, remote_heads=None,
          remotes=("origin",), remote_urls=None, commits=None, publish_fn=None,
          done_fn=None, ancestor=True, push_ok=True, api_ok=True):
    """gh answers list/view; git answers remote/remote -v/ls-remote/fetch/
    rev-parse/update-ref/merge-base/push; verify calls git's fetch itself (its
    fetch=True default); publish/mark_done record and defer to the given
    fakes. views keys an int for any slug or "slug:n" for a fork-specific
    answer; remote_urls maps each remote name to its `remote -v` URL."""
    calls = []
    views = views or {}
    verdicts = verdicts or {}
    remote_urls = remote_urls or \
        {r: f"https://github.com/o/{tmp_path.name}.git" for r in remotes}
    if remote_heads is None:                        # the common case: the PR's
        remote_heads = {f"origin/{v['headRefName']}": v["headRefOid"]  # remote has
                        for v in views.values() if isinstance(v, dict)}  # its head

    def gh(*args):
        calls.append(("gh",) + tuple(args))
        if args[:2] == ("pr", "list"):
            return json.dumps(prs if prs is not None else [])
        if args[:2] == ("pr", "view"):
            slug = args[args.index("--repo") + 1] if "--repo" in args else ""
            found = views.get(f"{slug}:{args[2]}", views.get(int(args[2]), {}))
            return json.dumps(found) if found else ""
        if args[:1] == ("api",):
            return "{}" if api_ok else None
        return ""

    def git(repo, *a, env=None):
        calls.append(("git",) + tuple(a))
        if a[:2] == ("remote", "-v"):
            return 0, "".join(f"{n}\t{u} (fetch)\n" for n, u in remote_urls.items())
        if a[:1] == ("remote",):
            return 0, "".join(r + "\n" for r in remote_urls)
        if a[:1] == ("ls-remote",):
            branch = str(a[2]).rsplit("/", 1)[-1] if len(a) > 2 else ""
            sha = remote_heads.get(f"{a[1]}/{branch}")
            return (0, f"{sha}\t{a[2]}\n") if sha else (0, "")
        if a[:3] == ("rev-parse", "--verify", "-q"):
            ref = str(a[-1])
            if ref.endswith("^{commit}"):
                sha = ref[:-len("^{commit}")]
                return (0, sha + "\n") if commits is None or sha in commits else (1, "")
            if ref in remote_heads:
                return 0, remote_heads[ref] + "\n"
            return 1, ""
        if a[:2] == ("merge-base", "--is-ancestor"):
            return (0 if ancestor else 1), ""
        if a[:1] == ("push",):
            return (0 if push_ok else 1), "" if push_ok else "rejected"
        return 0, ""

    def verify(branch, base="main", remote="origin", fetch=True):
        calls.append(("verify", branch, base, remote, fetch))
        if fetch:
            git(repo_root, "fetch", "-q", remote)   # verify's own fetch=True step
        spec = verdicts.get(branch, True)
        if isinstance(spec, dict):
            return SimpleNamespace(**spec)
        safe = bool(spec)
        return SimpleNamespace(
            safe=safe, head=H, base_sha=B,
            counts={"passed": 5, "failed": 0, "skipped": 0},
            line=f"safe-merge: verified {H[:7]} - suite -> 5 passed, 0 failed, 0 skipped",
            reasons=[] if safe else ["2 failed"])

    def publish(name, dry_run):
        calls.append(("publish", name, dry_run))
        if publish_fn:
            return publish_fn(name, dry_run)
        return {"ok": True, "result": "dry-run" if dry_run else "published",
                "detail": "ok"}

    def mark_done(repo, filename):
        calls.append(("mark_done", repo, filename))
        return done_fn(repo, filename) if done_fn else {"ok": True, "status": "Done"}

    repo_root = tmp_path
    return SimpleNamespace(
        gh=gh, git=git, verify=verify, diff=lambda n, slug=None: "",
        directive_status=lambda b: None, canonical_remote=lambda: "origin",
        publish=publish, mark_done=mark_done), calls


def merge_log(st):
    try:
        return [json.loads(line) for line in
                safe_merge.log_path(st).read_text(encoding="utf-8").splitlines()
                if line.strip()]
    except OSError:
        return []


def evidence(repo_root, branch, head, st, *, safe=True, verdict="MERGE"):
    """The stored D1/D2 evidence the defer gate requires at this head: the
    verify lane's report and the review step's verdict, written through their
    own path functions so the fixture never paraphrases the layout."""
    repo = repo_root.name
    report = verify_lane.report_path(st.state_dir, repo, branch, head)
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps(
        {"sha": head, "safe": safe, "line": f"safe-merge: verified {head[:7]}",
         "reasons": [] if safe else ["2 failed"]}), encoding="utf-8")
    vpath = review_step.verdict_path(st.reviews, repo, branch, head)
    vpath.parent.mkdir(parents=True, exist_ok=True)
    vpath.write_text(json.dumps(
        {"verdict": verdict, "sha": head, "repo": repo, "branch": branch}),
        encoding="utf-8")
    return report, vpath


def reviewed(repo_root, branch, head, st):
    review_step.save_verdict(st.reviews, repo_root.name, branch, head,
                             {"verdict": "MERGE", "sha": head})


def gh_calls(calls, verb):
    return [c for c in calls if c[:2] == ("gh", "pr") and c[2] == verb]


def directive_file(repo, filename, branch):
    d = repo / "docs" / "directives"
    d.mkdir(parents=True)
    (d / filename).write_text(
        "# Demo\n\n<!-- queue:start -->\n## Queue\n\n| Field | Value |\n|---|---|\n"
        f"| Status | Review |\n| Branch | {branch} |\n<!-- queue:end -->\n",
        encoding="utf-8")


# --- §4.2 protected -------------------------------------------------------


def test_a_protected_repo_is_refused_before_any_seam_runs(tmp_path, monkeypatch):
    monkeypatch.setattr(merge_ready, "PROTECTED", {"ProtectedLists"})
    repo = tmp_path / "ProtectedLists"
    repo.mkdir()
    sm, calls = seams(tmp_path, views={1: view(1)})
    out = safe_merge.merge(repo, ["1"], apply=True, slug=SLUG,
                           settings=settings(tmp_path), seams=sm)
    assert out[0].action == "error" and "protected" in out[0].detail
    assert calls == []


# --- PR path ----------------------------------------------------------------


def test_a_safe_pr_merges_pinned_to_the_reviewed_head(tmp_path):
    st = settings(tmp_path)
    evidence(tmp_path, "b1", H, st)
    sm, calls = seams(tmp_path, views={1: view(1)})
    out = safe_merge.merge(tmp_path, ["1"], apply=True, slug=SLUG, settings=st, seams=sm)
    assert out[0].action == "merged"
    comment, merge = gh_calls(calls, "comment")[0], gh_calls(calls, "merge")[0]
    assert calls.index(comment) < calls.index(merge)      # the record exists first
    assert "safe-merge: verified" in comment[comment.index("--body") + 1]
    assert merge[merge.index("--match-head-commit") + 1] == H and "--merge" in merge
    recs = merge_log(st)
    assert [r["result"] for r in recs] == ["verified", "merged"]
    assert recs[-1]["head"] == H and recs[-1]["pr"] == 1


def test_a_head_that_moved_during_verification_is_refused_not_merged(tmp_path):
    st = settings(tmp_path)
    evidence(tmp_path, "b1", H, st)
    sm, calls = seams(tmp_path, views={1: view(1)},
                      verdicts={"b1": {"safe": True, "head": H2, "base_sha": B,
                                       "line": "x", "reasons": []}})
    out = safe_merge.merge(tmp_path, ["1"], apply=True, slug=SLUG, settings=st, seams=sm)
    assert out[0].action == "not safe" and "head moved" in out[0].detail
    assert gh_calls(calls, "merge") == []
    assert merge_log(st)[-1]["result"] == "refused"


def test_a_pr_that_fails_the_suite_is_not_merged_and_the_reason_is_logged(tmp_path):
    st = settings(tmp_path)
    evidence(tmp_path, "b1", H, st)
    sm, calls = seams(tmp_path, views={1: view(1)}, verdicts={"b1": False})
    out = safe_merge.merge(tmp_path, ["1"], apply=True, slug=SLUG, settings=st, seams=sm)
    assert out[0].action == "not safe"
    assert gh_calls(calls, "merge") == []
    stopped = [r for r in merge_log(st) if r["result"] == "stopped"]
    assert stopped and "2 failed" in stopped[0]["detail"]


def test_dry_run_verifies_but_touches_nothing(tmp_path):
    st = settings(tmp_path)
    evidence(tmp_path, "b1", H, st)
    sm, calls = seams(tmp_path, views={1: view(1)})
    out = safe_merge.merge(tmp_path, ["1"], slug=SLUG, settings=st, seams=sm)
    assert out[0].action == "would merge"
    assert any(c[0] == "verify" for c in calls)            # the suite ran - the evidence
    assert gh_calls(calls, "merge") == [] and gh_calls(calls, "comment") == []
    assert not safe_merge.log_path(st).exists()            # nothing logged on a dry run


# --- §4.6 the reviewed head lives on the other remote ---------------------------


def test_a_head_missing_from_the_pr_remote_is_published_as_merge_slug(tmp_path):
    st = settings(tmp_path)
    evidence(tmp_path, "b1", H, st)
    sm, calls = seams(tmp_path, views={1: view(1, title="Add the thing")},
                      remote_heads={}, commits={H})
    out = safe_merge.merge(tmp_path, ["1"], apply=True, slug=SLUG, settings=st, seams=sm)
    assert out[0].action == "published"
    assert ("git", "update-ref", "refs/heads/merge/add-the-thing", H) in calls
    assert ("publish", "merge/add-the-thing", False) in calls
    # verify runs against the published branch on the PR's remote
    assert ("verify", "merge/add-the-thing", "main", "origin", True) in calls
    assert gh_calls(calls, "merge") == []                  # retarget stays manual
    assert "gh pr edit 1" in out[0].detail
    assert merge_log(st)[-1]["result"] == "published"


def test_a_publish_refusal_stops_the_merge_without_ever_calling_gh(tmp_path):
    st = settings(tmp_path)
    evidence(tmp_path, "b1", H, st)
    sm, calls = seams(tmp_path, views={1: view(1)}, remote_heads={}, commits={H},
                      publish_fn=lambda name, dry: {"ok": False, "result": "refused",
                                                    "detail": "divergent commits"})
    out = safe_merge.merge(tmp_path, ["1"], apply=True, slug=SLUG, settings=st, seams=sm)
    assert out[0].action == "refused" and "divergent" in out[0].detail
    assert gh_calls(calls, "merge") == []
    assert merge_log(st)[-1]["result"] == "refused"


def test_a_head_on_no_remote_at_all_is_an_error(tmp_path):
    st = settings(tmp_path)
    evidence(tmp_path, "b1", H, st)
    sm, calls = seams(tmp_path, views={1: view(1)}, remote_heads={}, commits=set())
    out = safe_merge.merge(tmp_path, ["1"], apply=True, slug=SLUG, settings=st, seams=sm)
    assert out[0].action == "error" and "no remote" in out[0].detail
    assert gh_calls(calls, "merge") == []


# --- §4.5 serialization ---------------------------------------------------------


def test_the_queue_is_serialized_and_re_verifies_before_each_merge(tmp_path):
    st = settings(tmp_path)
    evidence(tmp_path, "b1", H, st)
    evidence(tmp_path, "b2", H, st)
    views = {1: view(1), 2: view(2)}
    sm, calls = seams(tmp_path, views=views)
    out = safe_merge.merge(tmp_path, ["1", "2"], apply=True, slug=SLUG,
                           settings=st, seams=sm)
    assert [o.action for o in out] == ["merged", "merged"]
    first_merge = calls.index(gh_calls(calls, "merge")[0])
    second_verify = calls.index(("verify", "b2", "main", "origin", True))
    assert first_merge < second_verify
    # the second verify left fetch on: a fresh fetch is its first git call
    assert calls[second_verify + 1] == ("git", "fetch", "-q", "origin")
    recs = merge_log(st)
    merged_recs = [r for r in recs if r["result"] == "merged"]
    assert [r["pr"] for r in merged_recs] == [1, 2]


def test_a_red_result_stops_the_run_and_files_the_fix_note(tmp_path):
    st = settings(tmp_path)
    evidence(tmp_path, "b1", H, st)
    evidence(tmp_path, "b2", H, st)
    views = {1: view(1), 2: view(2), 3: view(3)}
    sm, calls = seams(tmp_path, views=views, verdicts={"b2": False})
    out = safe_merge.merge(tmp_path, ["1", "2", "3"], apply=True, slug=SLUG,
                           settings=st, seams=sm)
    assert [o.action for o in out] == ["merged", "not safe"]
    assert not any(c[:3] == ("gh", "pr", "view") and c[3] == "3" for c in calls)
    stopped = [r for r in merge_log(st) if r["result"] == "stopped"]
    assert stopped and stopped[0]["pr"] == 2 and "2 failed" in stopped[0]["detail"]


# --- §4.7 mark_done --------------------------------------------------------------


def test_a_merged_directive_branch_marks_done_through_the_service(tmp_path):
    st = settings(tmp_path)
    repo = tmp_path / "AgentFlow"
    repo.mkdir()
    evidence(repo, "b1", H, st)
    directive_file(repo, "Demo_Directive.md", "b1")
    sm, calls = seams(repo, views={1: view(1)})
    out = safe_merge.merge(repo, ["1"], apply=True, slug=SLUG, settings=st, seams=sm)
    assert [o.action for o in out] == ["merged", "marked done"]
    assert ("mark_done", "AgentFlow", "Demo_Directive.md") in calls


def test_a_mark_done_refusal_is_reported_not_swallowed(tmp_path):
    st = settings(tmp_path)
    repo = tmp_path / "AgentFlow"
    repo.mkdir()
    evidence(repo, "b1", H, st)
    directive_file(repo, "Demo_Directive.md", "b1")
    sm, calls = seams(repo, views={1: view(1)},
                      done_fn=lambda r, f: {"error": "branch b1 is not merged into main"})
    out = safe_merge.merge(repo, ["1"], apply=True, slug=SLUG, settings=st, seams=sm)
    assert [o.action for o in out] == ["merged", "error"]
    assert "mark_done" in out[-1].detail and "not merged" in out[-1].detail
    assert merge_log(st)[-1]["result"] == "error"


# --- the branch path (no PR) ------------------------------------------------------


def test_a_branch_merges_by_ff_only_push_of_the_verified_head(tmp_path):
    st = settings(tmp_path)
    reviewed(tmp_path, "feature/x", H, st)
    sm, calls = seams(tmp_path, verdicts={"feature/x": True})
    out = safe_merge.merge(tmp_path, ["feature/x"], apply=True, settings=st, seams=sm)
    assert out[0].action == "merged"
    assert ("git", "push", "origin", f"{H}:refs/heads/main") in calls
    assert merge_log(st)[-1]["result"] == "merged"


def test_a_branch_that_would_not_fast_forward_is_refused(tmp_path):
    st = settings(tmp_path)
    reviewed(tmp_path, "feature/x", H, st)
    sm, calls = seams(tmp_path, verdicts={"feature/x": True}, ancestor=False)
    out = safe_merge.merge(tmp_path, ["feature/x"], apply=True, settings=st, seams=sm)
    assert out[0].action == "refused" and "fast-forward" in out[0].detail
    assert not any(c[:2] == ("git", "push") for c in calls)


# --- the verb is registered --------------------------------------------------------


def test_the_merge_verb_is_registered():
    """`agentflow merge` parses as a real subcommand: a missing <repo> exits
    through argparse, not 'unknown command'."""
    with pytest.raises(SystemExit):
        cli.main(["merge"])


# --- no ref: the sweep itself --------------------------------------------------------


def test_no_ref_delegates_to_merge_ready_sweep(tmp_path):
    st = settings(tmp_path)
    reviewed(tmp_path, "b9", H, st)
    sm, calls = seams(tmp_path, prs=[{"number": 9, "title": "t", "headRefName": "b9",
                                      "headRefOid": H, "baseRefName": "main",
                                      "isDraft": False}],
                      views={9: view(9, branch="b9")})
    out = safe_merge.merge(tmp_path, [], slug=SLUG, settings=st, seams=sm)
    assert gh_calls(calls, "list")
    assert out[0].action == "would merge"


# --- the deferral instinct (the Devin merge rule) -------------------------------


def test_a_deferred_pr_posts_needs_robert_and_never_merges(tmp_path):
    """No stored evidence at this head -> defer: exactly one needs-robert
    comment, a deferred merge_log line, exit code 4 - and neither the merge
    seam nor the verify seam runs at all."""
    st = settings(tmp_path)
    sm, calls = seams(tmp_path, views={1: view(1)})
    out = safe_merge.merge(tmp_path, ["1"], apply=True, slug=SLUG, settings=st,
                           seams=sm, actor="devin-overseer")
    assert [o.action for o in out] == ["deferred"]
    comments = gh_calls(calls, "comment")
    assert len(comments) == 1
    body = comments[0][comments[0].index("--body") + 1]
    assert body.startswith("needs-robert: ") and "as devin-overseer" in body
    assert gh_calls(calls, "merge") == []
    assert not any(c[0] == "verify" for c in calls)
    assert [r["result"] for r in merge_log(st)] == ["deferred"]
    assert safe_merge._exit_code(out) == 4


def test_a_second_deferral_run_posts_nothing_new(tmp_path):
    """The defer comment is idempotent on (reason, actor): the same run
    repeated posts nothing, and the outcome still says deferred -> exit 4.
    The command's own needs-robert note is the defer record, not a fresh
    hold - hold_comment skips it in both the held gate and the check."""
    st = settings(tmp_path)
    sm, calls = seams(tmp_path, views={1: view(1)})
    safe_merge.merge(tmp_path, ["1"], apply=True, slug=SLUG, settings=st,
                     seams=sm, actor="devin-overseer")
    posted = gh_calls(calls, "comment")[0]
    previous = posted[posted.index("--body") + 1]
    sm2, calls2 = seams(
        tmp_path, views={1: view(1, comments=[{"body": previous}])})
    out = safe_merge.merge(tmp_path, ["1"], apply=True, slug=SLUG, settings=st,
                           seams=sm2, actor="devin-overseer")
    assert [o.action for o in out] == ["deferred"]
    assert gh_calls(calls2, "comment") == []
    assert gh_calls(calls2, "merge") == []
    assert safe_merge._exit_code(out) == 4


def test_a_dry_run_deferral_writes_nothing_and_still_exits_4(tmp_path):
    st = settings(tmp_path)
    sm, calls = seams(tmp_path, views={1: view(1)})
    out = safe_merge.merge(tmp_path, ["1"], slug=SLUG, settings=st, seams=sm,
                           actor="devin-overseer")
    assert [o.action for o in out] == ["deferred"]
    assert gh_calls(calls, "comment") == [] and gh_calls(calls, "merge") == []
    assert not any(c[0] == "verify" for c in calls)     # defer costs no suite run
    assert not safe_merge.log_path(st).exists()
    assert safe_merge._exit_code(out) == 4


# --- hold-clear (register D-209): realistic data, every login rfd62794 ------

OWNER = "rfd62794"
AGENT_HOLD = "needs-robert: look\nheld-by: claude-reviewer"


def _clear(by="claude-duet-overseer", pin=H):
    return f"hold-clear: superseded at {pin}\ncleared-by: {by}"


def _hold_run(tmp_path, bodies, *, with_evidence=True, row=True):
    """`row`: a queue row naming b1, built by `devin` (its `-> Review` actor) -
    the only builder a hold-clear trusts; without one nothing clears."""
    st = settings(tmp_path)
    st.accounts = {"claude": {"github": OWNER}, "devin": {"github": OWNER}}
    if row:
        d = tmp_path / "docs" / "directives"
        d.mkdir(parents=True, exist_ok=True)
        (d / "Demo_Directive.md").write_text(
            "# Demo\n\n<!-- queue:start -->\n## Queue\n\n| Field | Value |\n|---|---|\n"
            "| Status | Review |\n| Branch | b1 |\n\n**Status log**\n"
            "- 2026-12-13 10:00 · devin · In progress → Review — built\n"
            "<!-- queue:end -->\n", encoding="utf-8")
    if with_evidence:
        evidence(tmp_path, "b1", H, st)
    comments = [{"body": b, "author": {"login": OWNER}} for b in bodies]
    sm, calls = seams(tmp_path, views={1: view(1, comments=comments, author=OWNER)})
    out = safe_merge.merge(tmp_path, ["1"], apply=True, slug=SLUG, settings=st, seams=sm)
    return out, calls


def test_a_signed_pinned_clear_unholds_a_signed_agent_hold(tmp_path):
    """Wiring: the held gate hands view_holds the trusted logins, the head and
    the queue row's builder. A signed agent hold followed by a signed clear
    from an actor that is neither holder nor builder is no hold."""
    out, calls = _hold_run(tmp_path, [AGENT_HOLD, _clear()])
    assert out[0].action == "merged"
    assert gh_calls(calls, "merge")


def test_roberts_unsigned_hold_stays_held_despite_a_signed_clear(tmp_path):
    out, calls = _hold_run(tmp_path, ["needs-robert: hold this for me", _clear()],
                           with_evidence=False)
    assert [o.action for o in out] == ["held"]
    assert out[0].detail == "a needs-robert: comment"
    assert not any(c[0] == "verify" for c in calls)
    assert gh_calls(calls, "merge") == []


def test_a_clear_pinned_to_a_stale_head_stays_held(tmp_path):
    out, calls = _hold_run(tmp_path, [AGENT_HOLD, _clear(pin=H2)], with_evidence=False)
    assert [o.action for o in out] == ["held"]
    assert not any(c[0] == "verify" for c in calls)


def test_the_builder_cannot_clear_under_any_name_of_its_family(tmp_path):
    """The row says `devin`; a Devin signing `devin-tower-overseer` is the
    same agent as far as the gate can tell - the hold stays."""
    for by in ("devin", "devin-tower-overseer"):
        out, calls = _hold_run(tmp_path / by, [AGENT_HOLD, _clear(by=by)],
                               with_evidence=False)
        assert [o.action for o in out] == ["held"], by
        assert out[0].detail == "a needs-robert: comment"
        assert gh_calls(calls, "merge") == []


def test_with_no_queue_row_the_author_fallback_builder_clears_nothing(tmp_path):
    """No row: builder_of falls back to the PR author's account, and every
    account maps to rfd62794 - so it cannot say who built it. Nothing clears."""
    out, calls = _hold_run(tmp_path, [AGENT_HOLD, _clear()], with_evidence=False,
                           row=False)
    assert [o.action for o in out] == ["held"]
    assert out[0].detail == "a needs-robert: comment"
    assert gh_calls(calls, "merge") == []


def test_deferral_exit_codes():
    """0 merged/clean, 1 any error, 4 deferred - the code the overseer reads
    "hand it to Robert" from."""
    Out = safe_merge.Outcome
    assert safe_merge._exit_code([Out(1, "t", "merged", "")]) == 0
    assert safe_merge._exit_code([Out(1, "t", "deferred", "r")]) == 4
    assert safe_merge._exit_code(
        [Out(1, "t", "deferred", "r"), Out(2, "u", "merged", "")]) == 4
    assert safe_merge._exit_code([Out(1, "t", "held", "r")]) == 0
    assert safe_merge._exit_code(
        [Out(1, "t", "error", "r"), Out(2, "u", "deferred", "x")]) == 1


def test_the_actor_of_record_reaches_the_log_and_the_comment(tmp_path, monkeypatch):
    """DQ_ACTOR=devin-overseer, not dispatched: the run resolves the real actor
    and it lands in every merge_log line and the posted comment body - never
    'cli'."""
    monkeypatch.setenv("DQ_ACTOR", "devin-overseer")
    st = settings(tmp_path)
    evidence(tmp_path, "b1", H, st)
    sm, calls = seams(tmp_path, views={1: view(1)})
    out = safe_merge.merge(tmp_path, ["1"], apply=True, slug=SLUG, settings=st,
                           seams=sm)
    assert out[0].action == "merged"
    recs = merge_log(st)
    assert recs and all(r["actor"] == "devin-overseer" for r in recs)
    comment = gh_calls(calls, "comment")[0]
    assert "as devin-overseer" in comment[comment.index("--body") + 1]


# --- the stored lane verdict (_evidence_rep) must be positively clean ----------

_REC_SUITE = {"passed": 5, "failed": 0, "skipped": 0, "failures_total": 0,
              "cmd": "uv run pytest"}


def _stored(tmp_path, suite_over=None, **rec_over):
    sd = tmp_path / "st"
    (sd / "evidence").mkdir(parents=True, exist_ok=True)
    rec = {"head": H, "base": B, "merged_tree": "t" * 40, "by": "devin",
           "at": "2026-11-09T15:00:00+00:00",
           "suite": {**_REC_SUITE, **(suite_over or {})}, **rec_over}
    (sd / "evidence" / f"{tmp_path.name}__{H[:12]}.json").write_text(
        json.dumps(rec), encoding="utf-8")
    return safe_merge._evidence_rep(
        SimpleNamespace(state_dir=sd), tmp_path.name, tmp_path,
        lambda *a, **k: (0, ""), head=H, base_sha=B)


def test_a_clean_stored_record_is_reusable_evidence(tmp_path):
    rep = _stored(tmp_path)
    assert rep is not None and rep.safe and rep.merged_tree == "t" * 40


@pytest.mark.parametrize("label,over", [
    ("timed out", {"timed_out": True}),
    ("verify error", {"verify_error": "boom"}),
    ("a non-zero exit code", {"suite_exit": 2}),
    ("skipped tests", {"skipped": 1}),
    ("failed missing", {"failed": None}),
    ("errors", {"error": 1}),
])
def test_an_unclean_stored_record_is_not_reusable(tmp_path, label, over):
    assert _stored(tmp_path, over) is None, label


def test_a_stored_record_without_a_merged_tree_or_with_integrity_is_not_reusable(tmp_path):
    assert _stored(tmp_path, merged_tree="") is None
    assert _stored(tmp_path, integrity=["unsigned commit"]) is None


def test_changes_needed_posted_during_the_suite_stops_the_pr_merge(tmp_path):
    st = settings(tmp_path)
    views = {7: view(7)}
    evidence(tmp_path, "b7", H, st)
    sm, calls = seams(tmp_path, views=views)
    suite = sm.verify

    def verify(*a, **kw):
        views[7]["comments"].append({"body": f"CHANGES-NEEDED at {H}",
                                     "author": {"login": "reviewer"}})
        return suite(*a, **kw)

    sm.verify = verify
    out = safe_merge.merge(tmp_path, ["7"], apply=True, slug=SLUG, settings=st,
                           seams=sm, actor="devin-overseer")
    assert out[0].action == "deferred" and "CHANGES-NEEDED" in out[0].detail
    assert not gh_calls(calls, "merge") and not gh_calls(calls, "comment")


# --- platform flags: Linux safe / Windows safe / both ---------------------------

def test_a_windows_flagged_pr_is_held_on_a_linux_run_and_never_merged(tmp_path):
    st = settings(tmp_path)
    evidence(tmp_path, "b1", H, st)
    v = dict(view(1), body="Before: x\n\nPlatform-safe: windows\n")
    sm, calls = seams(tmp_path, views={1: v})
    sm.platform = "linux"
    out = safe_merge.merge(tmp_path, ["1"], apply=True, slug=SLUG, settings=st, seams=sm)
    assert out[0].action == "held" and "needs a green Windows run" in out[0].detail
    assert not gh_calls(calls, "merge") and not gh_calls(calls, "comment")
    assert merge_log(st)[-1]["result"] == "refused"


def test_a_linux_flagged_pr_merges_on_a_linux_run_and_the_comment_names_it(tmp_path):
    st = settings(tmp_path)
    evidence(tmp_path, "b1", H, st)
    v = dict(view(1), labels=[{"name": "platform:linux-safe"}])
    sm, calls = seams(tmp_path, views={1: v})
    sm.platform = "linux"
    out = safe_merge.merge(tmp_path, ["1"], apply=True, slug=SLUG, settings=st, seams=sm)
    assert out[0].action == "merged"
    comment = gh_calls(calls, "comment")[0]
    assert "linux platform" in comment[comment.index("--body") + 1]


def test_a_stored_lane_verdict_is_this_install_s_run_and_holds_a_windows_flag(tmp_path):
    # Review of #1491: a stored verdict is only ever written by this install's own
    # verify, so on a Linux install it is a Linux run - never "platform unknown".
    st = settings(tmp_path)
    evidence(tmp_path, "b1", H, st)
    stored = _stored(tmp_path)
    assert stored is not None
    v = dict(view(1), body="Platform-safe: windows\n")
    sm, calls = seams(tmp_path, views={1: v})
    sm.platform = "linux"
    sm.stored_verdict = lambda head, bsha: stored
    out = safe_merge.merge(tmp_path, ["1"], apply=True, slug=SLUG, settings=st, seams=sm)
    assert out[0].action == "held" and "this was a Linux run" in out[0].detail
    assert not gh_calls(calls, "merge") and not gh_calls(calls, "comment")
    assert merge_log(st)[-1]["detail"].startswith("held: flagged Windows safe")


def test_a_wrong_platform_pr_is_held_before_the_suite_runs(tmp_path):
    st = settings(tmp_path)
    evidence(tmp_path, "b1", H, st)
    v = dict(view(1), labels=[{"name": "platform:windows-safe"}])
    sm, calls = seams(tmp_path, views={1: v})
    sm.platform = "linux"
    out = safe_merge.merge(tmp_path, ["1"], slug=SLUG, settings=st, seams=sm)
    assert out[0].action == "held"
    assert not any(c[0] == "verify" for c in calls)        # no suite spent


def test_linux_cloud_evidence_on_a_windows_box_runs_the_suite_here_for_a_windows_pr(tmp_path):
    st = settings(tmp_path)
    evidence(tmp_path, "b1", H, st)
    cloud = _stored(tmp_path)
    cloud.evidence_tier = "ledger-cloud"            # a Linux peer's run
    v = dict(view(1), body="Platform-safe: windows\n")
    sm, calls = seams(tmp_path, views={1: v})
    sm.platform = "win32"
    sm.stored_verdict = lambda head, bsha: cloud
    out = safe_merge.merge(tmp_path, ["1"], apply=True, slug=SLUG, settings=st, seams=sm)
    assert any(c[0] == "verify" for c in calls)            # this box's own run
    assert out[0].action == "merged"
