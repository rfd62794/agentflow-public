"""evidence(refresh=True) vs evidence(refresh=False) over REAL git.

The bookkeeping sweep fetches each repo once and then measures every row with
refresh=False (no per-row target/branch fetch). That is only a pure
performance change if, after that one fetch, the verdict is the same one
refresh=True would reach. These tests build a real bare "remote", a second
clone that plays the person merging on the remote, and the DemoRepo checkout
that plays the Tower; the pass's fetch is a plain `git fetch origin` (what
seams._fetch runs). No network: every remote is a local path.

Each case asserts the two modes agree on (kind, how, sha) AND pins the answer.
"""

import pytest

from directive_queue_mcp import merge_evidence
from directive_queue_mcp import queue_block as qb

from tests_queue.conftest import run_git

from agentflow_loop import bookkeeping_pass as bpass
from agentflow_loop import queue_bookkeeping_seams as seams_mod


@pytest.fixture
def world(repo, tmp_path):
    """(checkout, pusher): `pusher` is a second clone of the bare origin, the
    remote's other writer. The checkout has not fetched anything it pushes."""
    bare = run_git(repo, "remote", "get-url", "origin").strip()
    pusher = tmp_path / "pusher"
    run_git(tmp_path, "clone", "-q", bare, str(pusher))
    return repo, pusher


def _commit(repo, relpath, content, msg):
    path = repo / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    run_git(repo, "add", "--", relpath)
    run_git(repo, "commit", "-q", "-m", msg)
    return run_git(repo, "rev-parse", "HEAD").strip()


def _sha(repo, ref):
    return run_git(repo, "rev-parse", ref).strip()


def _branch_with_work(pusher):
    """origin/main + one branch commit pushed as directive/x. Returns (base, head)."""
    base = _sha(pusher, "main")
    run_git(pusher, "checkout", "-q", "-b", "directive/x")
    head = _commit(pusher, "src/work.py", "w\n", "the work")
    run_git(pusher, "push", "-q", "origin", "directive/x")
    run_git(pusher, "checkout", "-q", "main")
    return base, head


def _state(base, head, branch="directive/x"):
    return qb.QueueState("Review", "claude", branch, base_commit=base,
                         head_commit=head)


def _both(checkout, state, *, fetch=True):
    """The sweep's order of events: ONE pass fetch, then evidence both ways."""
    if fetch:
        run_git(checkout, "fetch", "-q", "origin")
    text = "# P\n\n## Scope\n\n- `src/work.py`\n"
    full = merge_evidence.evidence(checkout, state, "main", "origin",
                                   directive_text=text, refresh=True)
    fast = merge_evidence.evidence(checkout, state, "main", "origin",
                                   directive_text=text, refresh=False)
    assert (fast.kind, fast.how, fast.sha) == (full.kind, full.how, full.sha), \
        (full, fast)
    return full, fast


def test_merged_by_a_merge_commit(world):
    checkout, pusher = world
    base, head = _branch_with_work(pusher)
    run_git(pusher, "merge", "-q", "--no-ff", "-m", "merge x", "directive/x")
    run_git(pusher, "push", "-q", "origin", "main")
    full, fast = _both(checkout, _state(base, head))
    assert (full.kind, fast.kind) == ("merged", "merged")
    assert fast.how == "ancestor" and fast.sha == head


def test_squash_merged(world):
    checkout, pusher = world
    base, head = _branch_with_work(pusher)
    run_git(pusher, "merge", "-q", "--squash", "directive/x")
    run_git(pusher, "commit", "-q", "-m", "squash x")
    run_git(pusher, "push", "-q", "origin", "main")
    full, fast = _both(checkout, _state(base, head))
    assert (full.kind, fast.kind) == ("merged", "merged")
    assert fast.how == "squash_contained"


def test_branch_deleted_after_merge(world):
    checkout, pusher = world
    base, head = _branch_with_work(pusher)
    run_git(pusher, "merge", "-q", "--no-ff", "-m", "merge x", "directive/x")
    run_git(pusher, "push", "-q", "origin", "main")
    run_git(pusher, "push", "-q", "origin", "--delete", "directive/x")
    run_git(checkout, "fetch", "-q", "--prune", "origin")      # the branch is gone here too
    full, fast = _both(checkout, _state(base, head), fetch=False)
    assert (full.kind, fast.kind) == ("merged", "merged")
    assert fast.how == "ancestor"


def test_branch_moved_after_merge_recorded_head_still_merged(world):
    """The recorded head is the measured object: work pushed to the branch AFTER
    the merge does not un-merge it, in either mode."""
    checkout, pusher = world
    base, head = _branch_with_work(pusher)
    run_git(pusher, "merge", "-q", "--no-ff", "-m", "merge x", "directive/x")
    run_git(pusher, "push", "-q", "origin", "main")
    run_git(pusher, "checkout", "-q", "directive/x")
    _commit(pusher, "src/more.py", "m\n", "more work after the merge")
    run_git(pusher, "push", "-q", "origin", "directive/x")
    full, fast = _both(checkout, _state(base, head))
    assert (full.kind, fast.kind) == ("merged", "merged")
    assert fast.sha == head


@pytest.mark.parametrize("relpath, kind", [
    ("src/work.py", "unmerged"),    # more in-scope work: the measured tip never landed
    ("src/more.py", "merged"),      # out of scope: effective_tip stays on the merged work
])
def test_branch_moved_after_merge_with_no_recorded_head(world, relpath, kind):
    """No recorded head: the branch's effective tip is measured. A commit pushed
    after the merge changes the answer only when it is in-scope work - and the
    two modes agree either way."""
    checkout, pusher = world
    base, _ = _branch_with_work(pusher)
    run_git(pusher, "merge", "-q", "--no-ff", "-m", "merge x", "directive/x")
    run_git(pusher, "push", "-q", "origin", "main")
    run_git(pusher, "checkout", "-q", "directive/x")
    _commit(pusher, relpath, "later\n", "more work after the merge")
    run_git(pusher, "push", "-q", "origin", "directive/x")
    full, fast = _both(checkout, _state(base, None))
    assert (full.kind, fast.kind) == (kind, kind)


def test_no_recorded_head_merged_branch(world):
    checkout, pusher = world
    base, head = _branch_with_work(pusher)
    run_git(pusher, "merge", "-q", "--no-ff", "-m", "merge x", "directive/x")
    run_git(pusher, "push", "-q", "origin", "main")
    full, fast = _both(checkout, _state(base, None))
    assert (full.kind, fast.kind) == ("merged", "merged")
    assert fast.sha == head


def test_no_recorded_head_unmerged_branch(world):
    checkout, pusher = world
    base, _ = _branch_with_work(pusher)
    full, fast = _both(checkout, _state(base, None))
    assert (full.kind, fast.kind) == ("unmerged", "unmerged")


def test_a_failed_fetch_never_reads_merged(world, monkeypatch):
    """The remote merged the work but the pass's fetch cannot reach it: the
    sweep's fetched() skips the repo (its rows are never measured), and even if
    a row were measured on the stale refs - refresh=True would fail its own
    fetch the same silent way - neither mode may answer merged."""
    checkout, pusher = world
    # The checkout knows the branch (so a head is recorded) but not the merge.
    base = _sha(checkout, "main")
    run_git(checkout, "checkout", "-q", "-b", "directive/x")
    head = _commit(checkout, "src/work.py", "w\n", "the work")
    run_git(checkout, "checkout", "-q", "main")
    # Remote-side: the same commit lands on origin/main.
    run_git(checkout, "push", "-q", "origin", "directive/x")
    run_git(pusher, "fetch", "-q", "origin")
    run_git(pusher, "merge", "-q", "--no-ff", "-m", "merge x", "origin/directive/x")
    run_git(pusher, "push", "-q", "origin", "main")
    run_git(checkout, "remote", "set-url", "origin",
            str(checkout.parent / "no-such-remote.git"))      # now unreachable

    err = seams_mod._fetch(checkout)
    assert err and "git fetch origin" in err
    out = {"skipped": []}
    assert bpass.fetched(
        type("S", (), {"fetch": staticmethod(seams_mod._fetch),
                       "repo_root": staticmethod(lambda repo: checkout)}),
        "DemoRepo", {}, lambda line: None, out) is False
    assert out["skipped"] and "fetch failed" in out["skipped"][0]

    state = _state(base, head)
    full = merge_evidence.evidence(checkout, state, "main", "origin",
                                   directive_text="", refresh=True)
    fast = merge_evidence.evidence(checkout, state, "main", "origin",
                                   directive_text="", refresh=False)
    assert full.kind != "merged" and fast.kind != "merged"
    assert (fast.kind, fast.how, fast.sha) == (full.kind, full.how, full.sha)


def test_refresh_false_really_skips_the_fetch(world, monkeypatch):
    """refresh=False must not touch the network: a stale checkout answers from
    its own refs (unmerged), where refresh=True would fetch and see the merge."""
    checkout, pusher = world
    base, head = _branch_with_work(pusher)
    run_git(checkout, "fetch", "-q", "origin")                # knows the branch...
    run_git(pusher, "merge", "-q", "--no-ff", "-m", "merge x", "directive/x")
    run_git(pusher, "push", "-q", "origin", "main")           # ...but not the merge
    fast = merge_evidence.evidence(checkout, _state(base, head), "main", "origin",
                                   directive_text="", refresh=False)
    assert fast.kind == "unmerged"
    full = merge_evidence.evidence(checkout, _state(base, head), "main", "origin",
                                   directive_text="", refresh=True)
    assert full.kind == "merged"
