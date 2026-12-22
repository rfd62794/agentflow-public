"""agentflow merge-ready: fake gh and fake verify - no network, no git."""

import json
import subprocess
from types import SimpleNamespace

from agentflow_loop import merge_hold_deps, merge_ready

SLUG = "o/AgentFlow"
H = "a" * 40


def pr(n, branch=None, draft=False, base="main", head=H):
    return {"number": n, "title": f"PR {n}", "headRefName": branch or f"b{n}",
            "headRefOid": head, "baseRefName": base, "isDraft": draft}


def fake(prs, views=None, verdicts=None, fail=(), diffs=None, statuses=None):
    """gh answers list/view from the tables; comment/merge are recorded.

    `diffs` maps PR number -> fake `gh pr diff` text (the diff seam);
    `statuses` maps branch -> the directive state (status + text) a real
    `directive_status` seam would read from the queue file."""
    calls = []
    views = views or {}

    def gh(*args):
        calls.append(args)
        if args[:2] == ("pr", "list"):
            return json.dumps(prs)
        if args[:2] == ("pr", "view"):
            n = int(args[2])
            v = {"files": [], "comments": [], "headRefOid": H, "isDraft": False,
                 "baseRefName": "main"}
            v.update(views.get(n, {}))
            return json.dumps(v)
        if args[1] in fail:
            return None
        return ""

    def verify(branch, base):
        safe = (verdicts or {}).get(branch, True)
        return SimpleNamespace(safe=safe, head=H, line=f"safe-merge: verified {H[:7]} - suite -> 5 passed, 0 failed, 0 skipped",
                               reasons=[] if safe else ["2 failed"])
    return SimpleNamespace(gh=gh, verify=verify,
                           # reviewed: the review half is test_merge_review.py's
                           review_hold=lambda branch, head, view: None,
                           diff=lambda n: (diffs or {}).get(n, ""),
                           directive_status=lambda b: (statuses or {}).get(b)), calls


def acted(calls, verb):
    return [c for c in calls if c[:2] == ("pr", verb)]


def test_dry_run_reports_and_touches_nothing(tmp_path):
    seams, calls = fake([pr(1)])
    out = merge_ready.sweep(tmp_path, slug=SLUG, seams=seams)
    assert [(o.number, o.action) for o in out] == [(1, "would merge")]
    assert acted(calls, "comment") == [] and acted(calls, "merge") == []


def test_apply_posts_the_line_then_merges_pinned_to_the_verified_head(tmp_path):
    seams, calls = fake([pr(1)])
    out = merge_ready.sweep(tmp_path, slug=SLUG, apply=True, seams=seams)
    assert out[0].action == "merged"
    comment, merge = acted(calls, "comment")[0], acted(calls, "merge")[0]
    assert calls.index(comment) < calls.index(merge)             # the record exists first
    assert "safe-merge: verified" in comment[comment.index("--body") + 1]
    assert merge[merge.index("--match-head-commit") + 1] == H and "--merge" in merge


def test_holds_are_listed_for_robert_and_never_verified(tmp_path):
    prs = [pr(1, draft=True), pr(2, base="release"), pr(3), pr(4), pr(5), pr(6), pr(7)]
    views = {
        3: {"comments": [{"body": "needs-robert: a visual change"}]},
        4: {"files": [{"path": "packages/loop/pyproject.toml"}]},
        5: {"files": [{"path": "packages/queue/directive_queue_mcp/sandbox.py"}]},
        6: {"files": [{"path": "packages/web/agentflow_web/pages.py"}]},
        7: {"files": [{"path": ".github/workflows/tests.yml"}]},
    }
    verified = []
    seams, calls = fake(prs, views)
    real_verify = seams.verify
    seams.verify = lambda b, base: verified.append(b) or real_verify(b, base)
    out = merge_ready.sweep(tmp_path, slug=SLUG, apply=True, seams=seams)
    assert all(o.action == "held" for o in out) and verified == []
    details = {o.number: o.detail for o in out}
    assert details[1] == "draft" and "release" in details[2]
    assert "needs-robert" in details[3] and "dependencies" in details[4]
    assert "allow-list" in details[5] and "visual" in details[6] and "CI" in details[7]
    assert acted(calls, "merge") == []
    text = merge_ready.render(out, True)
    # draft (#1) and another base (#2) are not the owner's to clear
    assert "waiting for Robert: 5 PR(s) - #3, #4, #5, #6, #7" in text
    assert "held for other reasons: 2 PR(s)" in text


def test_a_draft_or_other_base_keeps_its_owner_hold_on_the_owner_line(tmp_path):
    prs = [pr(1, draft=True), pr(2, base="release"), pr(3, draft=True), pr(4, base="release")]
    views = {1: {"comments": [{"body": "needs-robert: spend?"}]},
             2: {"files": [{"path": ".github/workflows/t.yml"}]},
             4: {"files": [{"path": "packages/loop/pyproject.toml"}]}}
    seams, calls = fake(prs, views)
    text = merge_ready.render(merge_ready.sweep(tmp_path, slug=SLUG, seams=seams), False)
    assert "waiting for Robert: 3 PR(s) - #1, #2, #4" in text
    assert "held for other reasons: 1 PR(s)" in text
    assert "draft (also: a needs-robert: comment)" in text
    assert acted(calls, "merge") == [] and acted(calls, "comment") == []


def test_a_failing_verification_is_not_merged(tmp_path):
    seams, calls = fake([pr(1, branch="bad")], verdicts={"bad": False})
    out = merge_ready.sweep(tmp_path, slug=SLUG, apply=True, seams=seams)
    assert out[0].action == "not safe" and "2 failed" in out[0].detail
    assert acted(calls, "merge") == []


def test_a_queue_wait_timeout_holds_never_merges(tmp_path):
    """A verify() Report that queued out on the machine's one heavy-test slot
    is no code verdict: the sweep holds it with the held rows rather than
    calling it `not safe` - and never merges it."""
    seams, calls = fake([pr(1, branch="waited")])
    seams.verify = lambda b, base: SimpleNamespace(
        safe=False, head=H, queue_timeout=True, line="",
        reasons=["timeout (queue wait): HeavySlotTimeout: no slot free "
                 "after 2700s"])
    out = merge_ready.sweep(tmp_path, slug=SLUG, apply=True, seams=seams)
    assert out[0].action == "held" and out[0].detail == "timeout (queue wait)"
    assert acted(calls, "merge") == []
    text = merge_ready.render(out, True)
    assert "waiting for Robert" not in text          # a machine wait is no owner item
    assert "held for other reasons: 1 PR(s)" in text


def test_a_head_that_moved_during_verification_is_not_merged(tmp_path):
    seams, calls = fake([pr(1)], views={1: {"headRefOid": "b" * 40}})
    out = merge_ready.sweep(tmp_path, slug=SLUG, apply=True, seams=seams)
    assert out[0].action == "not safe" and "head moved" in out[0].detail
    assert acted(calls, "merge") == []


def test_no_merge_when_the_record_cannot_be_posted(tmp_path):
    seams, calls = fake([pr(1)], fail=("comment",))
    out = merge_ready.sweep(tmp_path, slug=SLUG, apply=True, seams=seams)
    assert out[0].action == "error" and acted(calls, "merge") == []


def test_the_merge_limit_holds_the_rest(tmp_path):
    seams, calls = fake([pr(1), pr(2), pr(3)])
    out = merge_ready.sweep(tmp_path, slug=SLUG, apply=True, limit=2, seams=seams)
    assert [o.action for o in out] == ["merged", "merged", "held"]
    assert len(acted(calls, "merge")) == 2


def test_protected_repos_are_refused_before_any_gh_call(tmp_path, monkeypatch):
    # opt-in protection (2026-10-12): the test names the set it needs
    monkeypatch.setattr(merge_ready, "PROTECTED", {"ProtectedLists"})
    seams, calls = fake([pr(1)])
    out = merge_ready.sweep(tmp_path, slug="o/ProtectedLists", apply=True, seams=seams)
    assert out[0].action == "error" and "protected" in out[0].detail and calls == []


def test_slug_is_read_from_the_origin_remote(tmp_path):
    for url in ("https://github.com/rfd62794/AgentFlow", "https://github.com/rfd62794/AgentFlow.git",
                "git@github.com:rfd62794/AgentFlow.git"):
        repo = tmp_path / str(abs(hash(url)))
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", url], check=True)
        assert merge_ready.slug_of(repo) == "rfd62794/AgentFlow"


def test_slug_prefers_the_canonical_remote_over_a_mirror_origin(tmp_path, monkeypatch):
    """The Tower checkout: origin is the fork, upstream is the
    SSH-alias canonical remote - PRs live on the canonical side only, so an
    origin read answered 'gh pr view failed' for every merge. The alias only
    counts because ssh config resolves it to github.com."""
    from agentflow_loop import merge_remote_url
    monkeypatch.setattr(merge_remote_url, "ssh_hostname",
                        lambda host, path=None: "github.com")
    repo = tmp_path / "AgentFlow"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin",
                    "https://github.com/rfd62794/AgentFlow.git"], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "upstream",
                    "git@github-rfd62794-agentflow:rfd62794/AgentFlow.git"], check=True)
    assert merge_ready.slug_of(repo) == "rfd62794/AgentFlow"


def test_slug_rejects_a_non_github_scp_remote(tmp_path, monkeypatch):
    """`git@gitlab.com:o/r` used to pass the generic user@host regex and come
    back as a GitHub slug; only github.com (literal or resolved) counts."""
    from agentflow_loop import merge_remote_url
    monkeypatch.setattr(merge_remote_url, "ssh_hostname",
                        lambda host, path=None: None)
    repo = tmp_path / "Repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin",
                    "git@gitlab.com:o/Repo.git"], check=True)
    assert merge_ready.slug_of(repo) is None


def test_slug_falls_back_to_origin_when_no_canonical_remote(tmp_path):
    repo = tmp_path / "SomeRepo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin",
                    "https://github.com/mirror-org/SomeRepo.git"], check=True)
    assert merge_ready.slug_of(repo) == "mirror-org/SomeRepo"


# --- _remote_head: exact-ref ls-remote against real repos --------------------
# The merge gate's fresh-base lookup. ls-remote patterns tail-match, so a
# `--heads origin main` query is answered by ANY <prefix>/main branch - a
# sorting neighbour can supply the wrong base sha. Real git, local-path
# remotes, no network.

def _git(repo, *args):
    r = subprocess.run(["git", "-C", str(repo), *args],
                       capture_output=True, text=True)
    assert r.returncode == 0, (args, r.stderr)
    return r.stdout.strip()


def _commit(repo, name, text):
    (repo / name).write_text(text)
    _git(repo, "add", name)
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t",
         "commit", "-q", "-m", "c")


def _seed_remote(remote, tag=""):
    """A seed repo whose `main` and `a/main` (sorts BEFORE main) tips were
    pushed to the bare `remote`. `tag` goes into the committed content so
    two seeds asked for different shas can never collide on one (identical
    content + same-second timestamps hash the same). Returns their shas."""
    seed = remote.parent / (remote.name + "-seed")
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True)
    _commit(seed, "f.txt", f"main-{tag}")
    main_sha = _git(seed, "rev-parse", "HEAD")
    _git(seed, "checkout", "-q", "-b", "a/main")
    _commit(seed, "f.txt", f"a/main-{tag}")
    a_sha = _git(seed, "rev-parse", "HEAD")
    _git(seed, "push", "-q", str(remote), "main", "a/main")
    return main_sha, a_sha


def test_remote_head_answers_the_exact_ref_not_a_sorting_neighbour(tmp_path):
    """refs/heads/a/main sorts before refs/heads/main and both tail-match a
    `main` pattern: first-line-wins could hand the merge gate a stranger's
    base sha. The query names refs/heads/<ref> and only that line answers."""
    main_sha, a_sha = _seed_remote(tmp_path / "remote.git")
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    _git(repo, "remote", "add", "origin", str(tmp_path / "remote.git"))
    assert merge_ready._remote_head(repo, "main") == main_sha
    assert merge_ready._remote_head(repo, "a/main") == a_sha
    assert merge_ready._remote_head(repo, "missing") is None


def test_remote_head_asks_the_canonical_remote_before_origin(tmp_path):
    """The Tower split: origin is the fork, upstream the canonical
    rfd62794 copy (named by a /rfd62794/ remote URL) - and when the two
    disagree about the base the canonical answer wins."""
    canon_sha, _ = _seed_remote(tmp_path / "rfd62794" / "remote.git", tag="canon")
    mirror_sha, _ = _seed_remote(tmp_path / "mirror.git", tag="mirror")
    repo = tmp_path / "workrepo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    _git(repo, "remote", "add", "origin", str(tmp_path / "mirror.git"))
    _git(repo, "remote", "add", "upstream", str(tmp_path / "rfd62794" / "remote.git"))
    assert canon_sha != mirror_sha
    assert merge_ready._canonical_remote(repo) == "upstream"
    assert merge_ready._remote_head(repo, "main") == canon_sha
    # ...and an explicit remote= asks that remote alone.
    assert merge_ready._remote_head(repo, "main", remote="origin") == mirror_sha


def test_remote_head_times_out_and_falls_back(tmp_path, monkeypatch):
    """An ls-remote that cannot answer inside the timeout is a failed lookup,
    not a hang: the next remote is tried, then None."""
    asked = []

    def fake_run(argv, **kw):
        asked.append((argv, kw.get("timeout")))
        if "ls-remote" in argv:
            raise subprocess.TimeoutExpired(argv, kw.get("timeout"))
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    monkeypatch.setattr(merge_ready.subprocess, "run", fake_run)
    assert merge_ready._remote_head(tmp_path, "main") is None
    ls = [kw for argv, kw in asked if "ls-remote" in argv]
    assert ls and all(t == merge_ready._REMOTE_TIMEOUT_S for t in ls)


# --- the safe-dependency exception (item 3) ----------------------------------
# Fake diffs only - no real PRs, no real gh calls. A diff that provably adds
# only a new packages/* workspace member is not held; everything else is.

DEP_FILES = [{"path": "pyproject.toml"}, {"path": "uv.lock"}]

MEMBER_DIFF = """\
diff --git a/pyproject.toml b/pyproject.toml
index 1111111..2222222 100644
--- a/pyproject.toml
+++ b/pyproject.toml
@@ -5,6 +5,7 @@ dependencies = [
     "agentflow-board",
     "agentflow-free",
+    "agentflow-new",
 ]
 [tool.uv.sources]
 agentflow-board = { workspace = true }
+agentflow-new = { workspace = true }
 agentflow-free = { workspace = true }
diff --git a/uv.lock b/uv.lock
index 3333333..4444444 100644
--- a/uv.lock
+++ b/uv.lock
@@ -70,6 +70,12 @@
+[[package]]
+name = "agentflow-new"
+version = "0.1.0"
+source = { editable = "packages/new" }
+dependencies = [
+    { name = "agentflow-board", editable = "packages/board" },
+]
     { name = "agentflow-free", editable = "packages/free" },
"""

THIRD_PARTY_DIFF = """\
diff --git a/pyproject.toml b/pyproject.toml
index 1111111..2222222 100644
--- a/pyproject.toml
+++ b/pyproject.toml
@@ -8,6 +8,7 @@
 [dependency-groups]
 dev = [
     "pytest>=8.0",
+    "requests>=2.0",
 ]
diff --git a/uv.lock b/uv.lock
index 3333333..4444444 100644
--- a/uv.lock
+++ b/uv.lock
@@ -120,6 +120,14 @@
+[[package]]
+name = "requests"
+version = "2.32.3"
+source = { registry = "https://pypi.org/simple" }
+sdist = { url = "https://files.pythonhosted.org/packages/x/requests-2.32.3.tar.gz", hash = "sha256:aaa" }
+wheels = [
+    { url = "https://files.pythonhosted.org/packages/x/requests-2.32.3-py3-none-any.whl", hash = "sha256:bbb" },
+]
"""

# --- header-shaped CONTENT lines inside a hunk (the `--- x` / `+++ x` fix) ---
# Same flaw the sibling fixed in merge_hold_rules._grant_sections: an added
# line whose own text begins "++ " diffs as "+++ x", a removed "-- " line as
# "--- x". Inside a hunk those are content, never file headers - mistaking
# one repoints `current` off the dep file (dropping its real lines, or hiding
# a non-member line behind the repoint), fires the deleted-dep-file early
# return on mid-hunk "+++ /dev/null" content, or fabricates a dep-file `seen`
# for a section the diff never carried.

MEMBER_PLUS_PLUS_DIFF = """\
diff --git a/pyproject.toml b/pyproject.toml
index 1111111..2222222 100644
--- a/pyproject.toml
+++ b/pyproject.toml
@@ -5,6 +5,8 @@ dependencies = [
    "agentflow-board",
    "agentflow-free",
+    "agentflow-new",
+++ a note the dep file now carries inside its hunk
 ]
 [tool.uv.sources]
 agentflow-board = { workspace = true }
+agentflow-new = { workspace = true }
 agentflow-free = { workspace = true }
diff --git a/uv.lock b/uv.lock
index 3333333..4444444 100644
--- a/uv.lock
+++ b/uv.lock
@@ -70,6 +70,12 @@
+[[package]]
+name = "agentflow-new"
+version = "0.1.0"
+source = { editable = "packages/new" }
+dependencies = [
+    { name = "agentflow-board", editable = "packages/board" },
+]
    { name = "agentflow-free", editable = "packages/free" },
"""

FOREIGN_DEP_HEADER_DIFF = """\
diff --git a/pyproject.toml b/pyproject.toml
index 1111111..2222222 100644
--- a/pyproject.toml
+++ b/pyproject.toml
@@ -5,6 +5,7 @@ dependencies = [
    "agentflow-board",
    "agentflow-free",
+    "agentflow-new",
 ]
 [tool.uv.sources]
 agentflow-board = { workspace = true }
+agentflow-new = { workspace = true }
 agentflow-free = { workspace = true }
diff --git a/src/x.py b/src/x.py
index 5555555..6666666 100644
--- a/src/x.py
+++ b/src/x.py
@@ -1,1 +1,3 @@
 x = 1
+++ b/uv.lock
+{ name = "agentflow-new", editable = "packages/new" }
"""

DASH_DEVNULL_DIFF = """\
diff --git a/pyproject.toml b/pyproject.toml
index 1111111..2222222 100644
--- a/pyproject.toml
+++ b/pyproject.toml
@@ -3,4 +3,5 @@ dependencies = [
    "agentflow-board",
--- a stale comment the dep file drops
+    "agentflow-new",
+++ /dev/null
    "agentflow-free",
 ]
diff --git a/uv.lock b/uv.lock
index 3333333..4444444 100644
--- a/uv.lock
+++ b/uv.lock
@@ -70,1 +70,2 @@
+name = "agentflow-new"
"""


def test_a_workspace_member_only_diff_merges_through_on_a_plain_branch(tmp_path):
    seams, calls = fake([pr(1, branch="feature/x")], views={1: {"files": DEP_FILES}},
                        diffs={1: MEMBER_DIFF})
    out = merge_ready.sweep(tmp_path, slug=SLUG, apply=True, seams=seams)
    assert out[0].action == "merged" and acted(calls, "merge")


def test_b_alone_is_sufficient_a_member_diff_merges_from_a_done_directive_branch(tmp_path):
    """(b) qualifies on its own regardless of the branch or its directive's
    status - the Draft/Done gate in (a) is never consulted for a provable
    workspace-member registration."""
    for status in ("Draft", "Done"):
        branch = "directive/demo-member"
        seams, calls = fake([pr(1, branch=branch)], views={1: {"files": DEP_FILES}},
                            diffs={1: MEMBER_DIFF},
                            statuses={branch: SimpleNamespace(status=status, text="x")})
        out = merge_ready.sweep(tmp_path, slug=SLUG, apply=True, seams=seams)
        assert out[0].action == "merged", (status, out[0])
        assert acted(calls, "merge")


def test_a_member_diff_that_also_bumps_a_dependency_still_holds(tmp_path):
    bump = MEMBER_DIFF + """\
diff --git a/requirements.txt b/requirements.txt
index 5555555..6666666 100644
--- a/requirements.txt
+++ b/requirements.txt
@@ -1,1 +1,1 @@
-pytest==8.0
+pytest==9.0
"""
    files = DEP_FILES + [{"path": "requirements.txt"}]
    seams, calls = fake([pr(1, branch="feature/x")], views={1: {"files": files}},
                        diffs={1: bump})
    out = merge_ready.sweep(tmp_path, slug=SLUG, apply=True, seams=seams)
    assert out[0].action == "held" and "dependencies" in out[0].detail
    assert acted(calls, "merge") == []


def test_a_new_third_party_package_holds_from_a_live_directive_branch_unless_named(tmp_path):
    branch = "directive/demo-dep"
    for status in ("Approved", "In progress", "Review"):
        seams, calls = fake([pr(1, branch=branch)], views={1: {"files": DEP_FILES}},
                            diffs={1: THIRD_PARTY_DIFF},
                            statuses={branch: SimpleNamespace(
                                status=status, text="the work, no dependency named")})
        out = merge_ready.sweep(tmp_path, slug=SLUG, apply=True, seams=seams)
        assert out[0].action == "held" and "dependencies" in out[0].detail
        assert acted(calls, "merge") == []


def test_a_third_party_package_named_by_its_own_live_directive_merges(tmp_path):
    branch = "directive/demo-dep"
    for status in ("Approved", "In progress", "Review"):
        seams, calls = fake([pr(1, branch=branch)], views={1: {"files": DEP_FILES}},
                            diffs={1: THIRD_PARTY_DIFF},
                            statuses={branch: SimpleNamespace(
                                status=status, text="add the requests dependency")})
        out = merge_ready.sweep(tmp_path, slug=SLUG, apply=True, seams=seams)
        assert out[0].action == "merged", (status, out[0])


def test_a_named_third_party_package_still_holds_from_a_non_live_directive(tmp_path):
    branch = "directive/demo-dep"
    for status in ("Draft", "Done"):
        seams, calls = fake([pr(1, branch=branch)], views={1: {"files": DEP_FILES}},
                            diffs={1: THIRD_PARTY_DIFF},
                            statuses={branch: SimpleNamespace(
                                status=status, text="add the requests dependency")})
        out = merge_ready.sweep(tmp_path, slug=SLUG, apply=True, seams=seams)
        assert out[0].action == "held" and "dependencies" in out[0].detail
        assert acted(calls, "merge") == []


def test_a_third_party_package_always_holds_from_a_non_directive_branch(tmp_path):
    seams, calls = fake([pr(1, branch="feature/x")], views={1: {"files": DEP_FILES}},
                        diffs={1: THIRD_PARTY_DIFF})
    out = merge_ready.sweep(tmp_path, slug=SLUG, apply=True, seams=seams)
    assert out[0].action == "held" and "dependencies" in out[0].detail
    assert acted(calls, "merge") == []


def test_dependency_files_absent_from_the_diff_hold(tmp_path):
    """A truncated or missing diff can prove nothing - the hold stands."""
    seams, calls = fake([pr(1, branch="directive/demo-dep")],
                        views={1: {"files": DEP_FILES}}, diffs={1: ""},
                        statuses={"directive/demo-dep": SimpleNamespace(
                            status="Review", text="add the requests dependency")})
    out = merge_ready.sweep(tmp_path, slug=SLUG, apply=True, seams=seams)
    assert out[0].action == "held" and "dependencies" in out[0].detail


def test_a_plus_plus_content_line_inside_a_dep_hunk_keeps_its_attribution(tmp_path):
    """'+++ x' mid-hunk is content, not a file header: the dep-file lines
    after it still land in `added` (the pre-fix repoint dropped them), and
    the content line itself is collected as the addition it is - so the
    grammar sees it and the hold still stands."""
    added, removed, complete = merge_hold_deps._dep_diff_lines(
        MEMBER_PLUS_PLUS_DIFF, {"pyproject.toml", "uv.lock"})
    assert complete and removed == []
    assert '"agentflow-new",' in added
    assert "agentflow-new = { workspace = true }" in added
    assert "++ a note the dep file now carries inside its hunk" in added
    seams, calls = fake([pr(1, branch="feature/x")], views={1: {"files": DEP_FILES}},
                        diffs={1: MEMBER_PLUS_PLUS_DIFF})
    out = merge_ready.sweep(tmp_path, slug=SLUG, apply=True, seams=seams)
    assert out[0].action == "held" and "dependencies" in out[0].detail
    assert acted(calls, "merge") == []


def test_a_dep_path_content_line_in_another_hunk_cannot_fabricate_seen(tmp_path):
    """'+++ b/uv.lock' as added content inside src/x.py's hunk is not
    uv.lock's own header: a dep file the diff never really sectioned stays
    unseen - complete stays False and the hold stands."""
    added, removed, complete = merge_hold_deps._dep_diff_lines(
        FOREIGN_DEP_HEADER_DIFF, {"pyproject.toml", "uv.lock"})
    assert complete is False
    assert "agentflow-new = { workspace = true }" in added
    files = DEP_FILES + [{"path": "src/x.py"}]
    seams, calls = fake([pr(1, branch="feature/x")], views={1: {"files": files}},
                        diffs={1: FOREIGN_DEP_HEADER_DIFF})
    out = merge_ready.sweep(tmp_path, slug=SLUG, apply=True, seams=seams)
    assert out[0].action == "held" and "dependencies" in out[0].detail
    assert acted(calls, "merge") == []


def test_dash_dash_and_devnull_content_lines_inside_a_dep_hunk_stay_content(tmp_path):
    """A removed '-- x' line diffs as '--- x': it stays a removal (and fails
    the pure-additions lift), never a section reset. A mid-hunk
    '+++ /dev/null' is content too - it does not fire the deleted-dep-file
    early return."""
    added, removed, complete = merge_hold_deps._dep_diff_lines(
        DASH_DEVNULL_DIFF, {"pyproject.toml", "uv.lock"})
    assert removed == ["-- a stale comment the dep file drops"]
    assert "++ /dev/null" in added and complete
    seams, calls = fake([pr(1, branch="feature/x")], views={1: {"files": DEP_FILES}},
                        diffs={1: DASH_DEVNULL_DIFF})
    out = merge_ready.sweep(tmp_path, slug=SLUG, apply=True, seams=seams)
    assert out[0].action == "held" and "dependencies" in out[0].detail
    assert acted(calls, "merge") == []


def test_list_prs_returns_none_on_unparseable_output():
    """#523 review: an auth error can still produce stdout - 'no PRs' must only
    ever mean a real empty JSON list, never unparseable or non-list output."""
    gh = SimpleNamespace(gh=lambda *a: "graphQL error: not authenticated")
    assert merge_ready.list_prs(gh, SLUG) is None
    gh2 = SimpleNamespace(gh=lambda *a: '{"not": "a list"}')
    assert merge_ready.list_prs(gh2, SLUG) is None
    gh3 = SimpleNamespace(gh=lambda *a: "[]")
    assert merge_ready.list_prs(gh3, SLUG) == []
    gh4 = SimpleNamespace(gh=lambda *a: None)
    assert merge_ready.list_prs(gh4, SLUG) is None


def test_list_prs_asks_gh_for_more_than_fifty():
    """gh keeps only the newest --limit PRs: at 50 a repo with 69 open PRs lost its
    oldest ~19 (the beat digest called them 'no longer open'). The limit must cover
    well past 50, and still parse the answer."""
    asked = []
    gh = SimpleNamespace(gh=lambda *a: asked.append(a) or "[]")
    assert merge_ready.list_prs(gh, SLUG) == []
    [args] = asked
    assert int(args[args.index("--limit") + 1]) > 50
    assert int(args[args.index("--limit") + 1]) == merge_ready.PR_LIST_LIMIT


# --- the default-branch seam: the repo's own base, not a literal "main" --------


def test_a_master_default_repo_verifies_against_master(tmp_path):
    """Seams carrying default_branch: a PR based on master is not held and is
    verified against master - the base the repo actually merges into."""
    calls = []
    seams, _ = fake([pr(1, base="master")])
    seams.default_branch = lambda: "master"
    real_verify = seams.verify
    seams.verify = lambda b, base: calls.append((b, base)) or real_verify(b, base)
    out = merge_ready.sweep(tmp_path, slug=SLUG, apply=True, seams=seams)
    assert out[0].action == "merged" and calls == [("b1", "master")]


def test_a_main_pr_is_held_when_the_default_branch_is_master(tmp_path):
    seams, _ = fake([pr(1, base="main")])
    seams.default_branch = lambda: "master"
    out = merge_ready.sweep(tmp_path, slug=SLUG, apply=True, seams=seams)
    assert out[0].action == "held" and out[0].detail == "based on main, not master"


def test_seams_without_default_branch_keep_main_as_the_base(tmp_path):
    """Older fake seams (and every existing test) carry no default_branch -
    the getattr fallback keeps main."""
    calls = []
    seams, _ = fake([pr(1)])
    real_verify = seams.verify
    seams.verify = lambda b, base: calls.append(base) or real_verify(b, base)
    out = merge_ready.sweep(tmp_path, slug=SLUG, apply=True, seams=seams)
    assert out[0].action == "merged" and calls == ["main"]


# --- hold parity: the sweep's needs-robert leg is the gate's own predicate ----
# _owner_hold calls merge_hold_clear.view_holds - the predicate `agentflow
# merge` defers through - with the seams' trusted logins, so the sweep and the
# gate agree on what a hold is and on whether a hold-clear: cleared it
# (Robert's decision of 2026-12-13, register D-209).


def test_the_tools_own_needs_robert_note_is_not_a_hold(tmp_path):
    """`agentflow merge` posts `needs-robert: <reason>` with its Posted-by mark
    as the defer record; the old bare prefix scan counted it, the shared
    predicate skips it."""
    seams, calls = fake([pr(1)], views={1: {"comments": [{"body": (
        "needs-robert: no stored verify report for this head\n\n"
        "Posted by `agentflow merge` as devin-overseer.")}]}})
    out = merge_ready.sweep(tmp_path, slug=SLUG, apply=True, seams=seams)
    assert out[0].action == "merged" and acted(calls, "merge")


def test_a_hold_clear_comment_clears_nothing_in_the_sweep(tmp_path):
    """Seams with no trusted logins (and authorless comments) clear nothing:
    the earlier needs-robert: still holds the PR - the fail-closed answer."""
    seams, calls = fake([pr(1)], views={1: {"comments": [
        {"body": "needs-robert: look"},
        {"body": f"hold-clear: superseded at {H}"}]}})
    out = merge_ready.sweep(tmp_path, slug=SLUG, apply=True, seams=seams)
    assert out[0].action == "held" and "needs-robert" in out[0].detail
    assert acted(calls, "merge") == []


def _clear_view(hold, by="claude-duet-overseer", pin=H):
    """Realistic data: every login is rfd62794; actors name themselves."""
    bodies = [hold, f"hold-clear: superseded at {pin[:12]}\ncleared-by: {by}"]
    return {"author": {"login": "rfd62794"},
            "comments": [{"body": b, "author": {"login": "rfd62794"}} for b in bodies]}


AGENT_HOLD = "needs-robert: look\nheld-by: claude-reviewer"


def _trusted(seams):
    seams.trusted_logins = frozenset({"rfd62794"})
    seams.builder = lambda branch, view: "devin"
    return seams


def test_a_signed_clear_unholds_a_signed_agent_hold_in_the_sweep(tmp_path):
    seams, calls = fake([pr(1)], views={1: _clear_view(AGENT_HOLD)})
    out = merge_ready.sweep(tmp_path, slug=SLUG, apply=True, seams=_trusted(seams))
    assert out[0].action == "merged" and acted(calls, "merge")


def test_the_sweep_never_clears_roberts_unsigned_hold(tmp_path):
    seams, calls = fake([pr(1)], views={1: _clear_view("needs-robert: hold this for me")})
    out = merge_ready.sweep(tmp_path, slug=SLUG, apply=True, seams=_trusted(seams))
    assert out[0].action == "held" and "needs-robert" in out[0].detail
    assert acted(calls, "merge") == []


def test_the_builder_or_an_older_head_cannot_clear_in_the_sweep(tmp_path):
    for view in (_clear_view(AGENT_HOLD, by="devin-tower-overseer"),
                 _clear_view(AGENT_HOLD, pin="c" * 40)):
        seams, calls = fake([pr(1)], views={1: view})
        out = merge_ready.sweep(tmp_path, slug=SLUG, apply=True, seams=_trusted(seams))
        assert out[0].action == "held" and acted(calls, "merge") == []


# --- platform flags: a Windows-safe PR needs a Windows run -------------------------

def test_a_windows_flagged_pr_is_held_on_a_linux_run(tmp_path):
    seams, calls = fake([pr(1)], views={1: {"body": "Platform-safe: windows"}})
    seams.platform = "linux"
    out = merge_ready.sweep(tmp_path, slug=SLUG, apply=True, seams=seams)
    assert out[0].action == "held" and "needs a green Windows run" in out[0].detail
    assert not acted(calls, "merge")


def test_a_windows_flagged_pr_merges_on_a_windows_run(tmp_path):
    seams, calls = fake([pr(1)], views={1: {"labels": [{"name": "platform:windows-safe"}]}})
    seams.platform = "win32"
    out = merge_ready.sweep(tmp_path, slug=SLUG, apply=True, seams=seams)
    assert out[0].action == "merged" and acted(calls, "merge")


def test_a_both_flagged_or_unflagged_pr_merges_on_a_linux_run(tmp_path):
    for views in ({1: {"body": "Platform-safe: both"}}, None):
        seams, _calls = fake([pr(1)], views=views)
        seams.platform = "linux"
        out = merge_ready.sweep(tmp_path, slug=SLUG, apply=True, seams=seams)
        assert out[0].action == "merged", views
