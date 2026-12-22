"""merge_mergeable.settle: gh's lazy UNKNOWN, retried then settled locally.

AgentFlow #705 (2026-10-10): three re-checks over 30 s never left UNKNOWN
while `git merge-tree --write-tree` answered clean. CONFLICTING is a real
answer and is never retried.
"""

import json
from types import SimpleNamespace

from agentflow_loop import merge_mergeable

H = "a" * 40
B = "b" * 40


def seams(answers, *, tree=(0, "tree-oid\n"), remote_head=lambda ref: ref):
    """gh answers each re-query from `answers` then UNKNOWN forever; git's
    rev-parse confirms the asked ref as a local commit and every other call
    returns `tree` = (code, out); remote_head resolves a base name to itself
    by default (the ref stands in for the remote's sha) - pass a sha lambda,
    a failing stub, or None for no seam at all. Sleep records, never waits."""
    calls, sleeps, queue = [], [], list(answers)

    def gh(*args):
        calls.append(args)
        answer = queue.pop(0) if queue else "UNKNOWN"
        return None if answer is None else json.dumps({"mergeable": answer})

    def git(repo, *a, timeout=None):
        calls.append(a)
        if a[0] == "rev-parse":
            return (0, a[-1] + "\n")
        return tree

    ns = SimpleNamespace(gh=gh, git=git, sleep=sleeps.append)
    if remote_head is not None:
        ns.remote_head = remote_head
    return ns, calls, sleeps


def test_unknown_settles_on_a_retry():
    view = {"mergeable": "UNKNOWN"}
    sm, calls, sleeps = seams(["MERGEABLE"])
    assert merge_mergeable.settle(view, n=7, head=H, base="main", slug="o/r",
                                  repo_root="/r", seams=sm) == "MERGEABLE"
    assert sleeps == [3] and len(calls) == 1
    assert calls[0][:3] == ("pr", "view", "7")
    assert "mergeable,mergeStateStatus,headRefOid" in calls[0]
    assert view["mergeable"] == "MERGEABLE"
    assert "mergeable_source" not in view


def test_unknown_forever_falls_back_to_a_clean_merge_tree():
    view = {"mergeable": "UNKNOWN"}
    sm, calls, sleeps = seams([])
    assert merge_mergeable.settle(view, n=7, head=H, base="main", slug="o/r",
                                  repo_root="/r", seams=sm) == "MERGEABLE"
    assert sleeps == [3, 6, 12]
    assert [c for c in calls if c[0] == "pr"] == [
        ("pr", "view", "7", "--json", "mergeable,mergeStateStatus,headRefOid",
         "--repo", "o/r")] * 3
    assert ("merge-tree", "--write-tree", "main", H) in calls
    assert view["mergeable_source"] == "local-merge-tree"


def test_a_conflicted_merge_tree_keeps_the_gh_answer():
    sm, calls, _ = seams([], tree=(1, "CONFLICT (content): x\n"))
    out = merge_mergeable.settle({"mergeable": "UNKNOWN"}, n=7, head=H,
                                 base="main", repo_root="/r", seams=sm)
    assert out == "UNKNOWN"
    assert ("merge-tree", "--write-tree", "main", H) in calls


def test_conflicting_is_never_retried_and_never_merge_tree_checked():
    sm, calls, sleeps = seams([])
    out = merge_mergeable.settle({"mergeable": "CONFLICTING"}, n=7, head=H,
                                 base="main", repo_root="/r", seams=sm)
    assert out == "CONFLICTING" and calls == [] and sleeps == []


def test_mergeable_is_never_retried():
    sm, calls, sleeps = seams([])
    assert merge_mergeable.settle({"mergeable": "MERGEABLE"}, n=7, head=H,
                                  base="main", repo_root="/r", seams=sm) \
        == "MERGEABLE"
    assert calls == [] and sleeps == []


def test_no_repo_root_means_no_merge_tree_fallback():
    sm, calls, _ = seams([])
    out = merge_mergeable.settle({"mergeable": "UNKNOWN"}, n=7, head=H,
                                 base="main", repo_root=None, seams=sm)
    assert out == "UNKNOWN"
    assert not any(c[0] == "merge-tree" for c in calls)


def test_a_failed_requery_returns_the_gh_answer_unchanged():
    sm, calls, _ = seams([None])
    out = merge_mergeable.settle({"mergeable": "UNKNOWN"}, n=7, head=H,
                                 base="main", repo_root=None, seams=sm)
    assert out == "UNKNOWN" and len(calls) == 3


def test_a_clean_merge_tree_runs_against_the_remote_resolved_base_sha():
    """The fallback measures the remote's tip of `base` - the resolved sha,
    never the local branch name a stale checkout could point anywhere."""
    view = {"mergeable": "UNKNOWN"}
    sm, calls, _ = seams([], remote_head=lambda ref: B)
    assert merge_mergeable.settle(view, n=7, head=H, base="main", slug="o/r",
                                  repo_root="/r", seams=sm) == "MERGEABLE"
    trees = [c for c in calls if c[0] == "merge-tree"]
    assert trees == [("merge-tree", "--write-tree", B, H)]
    assert view["mergeable"] == "MERGEABLE"
    assert view["mergeable_source"] == "local-merge-tree"
    assert view["mergeable_base_sha"] == B


def test_no_remote_head_seam_means_no_merge_tree_fallback():
    sm, calls, _ = seams([], remote_head=None)
    view = {"mergeable": "UNKNOWN"}
    out = merge_mergeable.settle(view, n=7, head=H, base="main",
                                 repo_root="/r", seams=sm)
    assert out == "UNKNOWN"
    assert "mergeable_source" not in view
    assert not any(c[0] == "merge-tree" for c in calls)


def test_a_failed_remote_head_lookup_leaves_the_gh_answer():
    def boom(ref):
        raise OSError("offline")
    for stub in (boom, lambda ref: None, lambda ref: ""):
        sm, calls, _ = seams([], remote_head=stub)
        view = {"mergeable": "UNKNOWN"}
        out = merge_mergeable.settle(view, n=7, head=H, base="main",
                                     repo_root="/r", seams=sm)
        assert out == "UNKNOWN", stub
        assert "mergeable_source" not in view
        assert not any(c[0] == "merge-tree" for c in calls)


def test_an_unfetchable_resolved_base_does_not_settle():
    calls = []

    def git(repo, *a, timeout=None):
        calls.append(a)
        if a[0] == "rev-parse":
            return (1, "")                       # the sha is never here
        if a[0] == "fetch":
            return (128, "fetch failed")
        return (0, "tree-oid\n")

    sm = SimpleNamespace(gh=lambda *a: json.dumps({"mergeable": "UNKNOWN"}),
                         git=git, remote_head=lambda ref: B,
                         sleep=lambda s: None)
    view = {"mergeable": "UNKNOWN"}
    out = merge_mergeable.settle(view, n=7, head=H, base="main",
                                 repo_root="/r", seams=sm)
    assert out == "UNKNOWN"
    assert ("fetch", "-q", "origin") in calls
    assert not any(c[0] == "merge-tree" for c in calls)
    assert "mergeable_base_sha" not in view


def test_a_resolved_base_absent_locally_is_fetched_then_measured():
    calls = []

    def git(repo, *a, timeout=None):
        calls.append(a)
        if a[0] == "rev-parse":
            present = any(c[0] == "fetch" for c in calls)
            return (0, B + "\n") if present else (1, "")
        if a[0] == "fetch":
            return (0, "")
        return (0, "tree-oid\n")

    sm = SimpleNamespace(gh=lambda *a: json.dumps({"mergeable": "UNKNOWN"}),
                         git=git, remote_head=lambda ref: B,
                         sleep=lambda s: None)
    view = {"mergeable": "UNKNOWN"}
    assert merge_mergeable.settle(view, n=7, head=H, base="main",
                                  repo_root="/r", seams=sm) == "MERGEABLE"
    assert ("fetch", "-q", "origin") in calls
    assert ("merge-tree", "--write-tree", B, H) in calls
    assert view["mergeable_base_sha"] == B


def test_a_conflicted_fresh_base_records_the_sha_and_stays_unknown():
    view = {"mergeable": "UNKNOWN"}
    sm, calls, _ = seams([], tree=(1, "CONFLICT (content): x\n"),
                         remote_head=lambda ref: B)
    out = merge_mergeable.settle(view, n=7, head=H, base="main",
                                 repo_root="/r", seams=sm)
    assert out == "UNKNOWN"
    assert ("merge-tree", "--write-tree", B, H) in calls
    assert view["mergeable_base_sha"] == B
    assert "mergeable_source" not in view


def test_the_fetch_and_merge_tree_calls_carry_a_timeout():
    """Every remote read on this path answers inside ~30 s or counts as a
    failed lookup - a hung fetch or merge-tree must never hang the gate."""
    calls = []

    def git(repo, *a, timeout=None):
        calls.append((a, timeout))
        if a[0] == "rev-parse":
            fetched = any(c[0][0] == "fetch" for c in calls)
            return (0, B + "\n") if fetched else (1, "")
        return (0, "tree-oid\n")

    sm = SimpleNamespace(gh=lambda *a: json.dumps({"mergeable": "UNKNOWN"}),
                         git=git, remote_head=lambda ref: B,
                         sleep=lambda s: None)
    assert merge_mergeable.settle({"mergeable": "UNKNOWN"}, n=7, head=H,
                                  base="main", repo_root="/r", seams=sm) \
        == "MERGEABLE"
    timed = {a[0]: t for a, t in calls}
    assert timed["fetch"] == merge_mergeable._GIT_TIMEOUT_S
    assert timed["merge-tree"] == merge_mergeable._GIT_TIMEOUT_S


def test_a_git_call_that_raises_does_not_settle():
    """A seam that raises (a TimeoutExpired out of the real _git) is a failed
    lookup: the gh answer stands, a defer never a merge."""
    def git(repo, *a, timeout=None):
        if a[0] == "merge-tree":
            raise TimeoutError("timed out")
        if a[0] == "rev-parse":
            return (0, B + "\n")
        return (0, "")

    sm = SimpleNamespace(gh=lambda *a: json.dumps({"mergeable": "UNKNOWN"}),
                         git=git, remote_head=lambda ref: B,
                         sleep=lambda s: None)
    view = {"mergeable": "UNKNOWN"}
    assert merge_mergeable.settle(view, n=7, head=H, base="main",
                                  repo_root="/r", seams=sm) == "UNKNOWN"
    assert "mergeable_source" not in view
