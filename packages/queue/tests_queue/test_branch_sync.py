"""branch_sync tests: the resync merge a reused dispatch branch gets before the
agent starts — the base merge, the queue-file-only auto-resolution, and the
-rN carry-over that keeps an older branch's real commits from being stranded.

Tmp git repos like test_worktree.py; resync() is called directly so the merge
can be driven without a full dispatch.
"""

import subprocess
from pathlib import Path

import pytest

from agentflow_loop import stale
from directive_queue_mcp import branch_sync
from tests_queue.conftest import run_git

_QUEUE_BLOCK = ("<!-- queue:start -->\n## Queue\n\n| Status | {status} |\n"
                "<!-- queue:end -->")


def _wt(repo: Path, tmp_path: Path, branch: str, start: str = "main") -> Path:
    """A worktree on `branch` cut at `start`."""
    run_git(repo, "branch", branch, start)
    wt = tmp_path / f"wt-{branch.split('/')[-1]}"
    run_git(repo, "worktree", "add", str(wt), branch)
    return wt


def _commit_file(root: Path, name: str, text: str, msg: str) -> None:
    target = root / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    run_git(root, "add", name)
    run_git(root, "commit", "-q", "-m", msg)


def test_a_clean_behind_branch_merges(repo, tmp_path):
    wt = _wt(repo, tmp_path, "directive/demo-x")
    _commit_file(wt, "w.txt", "work\n", "branch work")
    _commit_file(repo, "m1.txt", "1\n", "main 1")
    _commit_file(repo, "m2.txt", "2\n", "main 2")

    result = branch_sync.resync(repo, wt, "directive/demo-x", "main", None)

    assert result.ok
    assert result.note == "resynced: merged main into directive/demo-x (2 commit(s), clean)"
    assert (wt / "m2.txt").exists()
    log = run_git(repo, "log", "--format=%an|%P", "-1", "directive/demo-x")
    author, _, parents = log.partition("|")
    assert author == "agentflow-verify" and len(parents.split()) == 2


def test_a_code_conflict_returns_not_ok_and_leaves_no_half_merge(repo, tmp_path):
    wt = _wt(repo, tmp_path, "directive/demo-x")
    _commit_file(wt, "shared.txt", "branch side\n", "branch edit")
    tip = run_git(repo, "rev-parse", "directive/demo-x").strip()
    _commit_file(repo, "shared.txt", "main side\n", "main edit")

    result = branch_sync.resync(repo, wt, "directive/demo-x", "main", None)

    # The verdict itself refuses before any merge is attempted.
    assert not result.ok
    assert result.note == "stale branch: code conflicts with main: shared.txt"
    assert run_git(repo, "rev-parse", "directive/demo-x").strip() == tip
    assert run_git(wt, "status", "--porcelain") == ""


def test_a_merge_time_code_conflict_aborts_cleanly(repo, tmp_path):
    """The verdict said ok (the tip it was computed on had moved on) but the
    real merge conflicts on code: abort, ok=False, no half-merged worktree."""
    wt = _wt(repo, tmp_path, "directive/demo-x")
    _commit_file(wt, "shared.txt", "branch side\n", "branch edit")
    _commit_file(repo, "shared.txt", "main side\n", "main edit")
    verdict = stale.StaleVerdict(ok=True, behind=1, base_ref="main",
                               tip=run_git(repo, "rev-parse",
                                           "directive/demo-x").strip())

    result = branch_sync.resync(repo, wt, "directive/demo-x", "main", verdict)

    assert not result.ok
    assert result.note == "stale branch: code conflicts with main: shared.txt"
    assert run_git(wt, "status", "--porcelain") == ""
    assert run_git(repo, "rev-parse", "directive/demo-x").strip() == verdict.tip
    # no MERGE_HEAD: the abort completed rather than leaving a merge in progress
    with pytest.raises(subprocess.CalledProcessError):
        run_git(wt, "rev-parse", "--verify", "--quiet", "MERGE_HEAD")


def test_a_queue_only_conflict_is_auto_resolved(repo, tmp_path):
    """Every unmerged path is under docs/directives/ and the branch's side
    differs from the merge-base only inside the queue block: take the base's
    copy and commit the merge."""
    d = repo / "docs" / "directives"
    d.mkdir(parents=True, exist_ok=True)
    (d / "D.md").write_text("# Demo\n\nprose\n\n" + _QUEUE_BLOCK.format(status="Queued") + "\n",
                            encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "directive file")
    wt = _wt(repo, tmp_path, "directive/demo-x")
    _commit_file(wt, "docs/directives/D.md",
                 "# Demo\n\nprose\n\n" + _QUEUE_BLOCK.format(status="In progress") + "\n",
                 "branch status write")
    _commit_file(repo, "docs/directives/D.md",
                 "# Demo\n\nprose\n\n" + _QUEUE_BLOCK.format(status="Blocked") + "\n",
                 "main status write")
    main_copy = (d / "D.md").read_text(encoding="utf-8")

    result = branch_sync.resync(repo, wt, "directive/demo-x", "main", None)

    assert result.ok
    assert result.note == (
        "resynced: merged main into directive/demo-x "
        "(1 commits; queue-file conflicts auto-resolved: docs/directives/D.md)")
    assert (wt / "docs" / "directives" / "D.md").read_text(encoding="utf-8") == main_copy


def test_a_directive_prose_conflict_is_not_auto_resolved(repo, tmp_path):
    """A docs/directives/ file whose PROSE the branch edited is real work, not
    bookkeeping: the queue-block diff no longer covers it, so the merge aborts
    and the file is named."""
    d = repo / "docs" / "directives"
    d.mkdir(parents=True, exist_ok=True)
    (d / "D.md").write_text("# Demo\n\nprose\n\n" + _QUEUE_BLOCK.format(status="Queued") + "\n",
                            encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "directive file")
    wt = _wt(repo, tmp_path, "directive/demo-x")
    # The branch edited the prose AND the queue block: the diff vs merge-base
    # is no longer confined to the block.
    _commit_file(wt, "docs/directives/D.md",
                 "# Demo\n\nbranch prose\n\n" + _QUEUE_BLOCK.format(status="In progress") + "\n",
                 "branch edit")
    _commit_file(repo, "docs/directives/D.md",
                 "# Demo\n\nprose\n\n" + _QUEUE_BLOCK.format(status="Blocked") + "\n",
                 "main status write")

    result = branch_sync.resync(repo, wt, "directive/demo-x", "main", None)

    # merge-tree sees only a docs/directives/ conflict so the verdict is ok -
    # the merge-time check is what catches the branch's prose edit.
    assert not result.ok
    assert result.note == ("stale branch: code conflicts with main: "
                           "docs/directives/D.md")
    assert run_git(wt, "status", "--porcelain") == ""


def test_an_rN_branch_carries_over_the_siblings_real_commits(repo, tmp_path):
    """The Decision_Telemetry shape: directive/demo-x-r2 was re-cut from main
    while the real work stayed on directive/demo-x - the sibling merges first,
    before the base."""
    wt = _wt(repo, tmp_path, "directive/demo-x")
    _commit_file(wt, "real-work.txt", "the actual work\n", "real work")
    run_git(repo, "worktree", "remove", "--force", str(wt))
    run_git(repo, "worktree", "prune")
    wt = _wt(repo, tmp_path, "directive/demo-x-r2")

    result = branch_sync.resync(repo, wt, "directive/demo-x-r2", "main", None)

    assert result.ok
    assert result.note == ("carried over directive/demo-x into "
                           "directive/demo-x-r2 (1 commit(s))")
    assert (wt / "real-work.txt").exists()


def test_a_sibling_with_only_queue_commits_is_ignored(repo, tmp_path):
    wt = _wt(repo, tmp_path, "directive/demo-x")
    _commit_file(wt, "docs/directives/D.md",
                 "# Demo\n\n" + _QUEUE_BLOCK.format(status="In progress") + "\n",
                 "queue bookkeeping only")
    run_git(repo, "worktree", "remove", "--force", str(wt))
    run_git(repo, "worktree", "prune")
    wt = _wt(repo, tmp_path, "directive/demo-x-r2")
    tip = run_git(repo, "rev-parse", "directive/demo-x-r2").strip()

    result = branch_sync.resync(repo, wt, "directive/demo-x-r2", "main", None)

    assert result.ok and result.note == ""
    assert run_git(repo, "rev-parse", "directive/demo-x-r2").strip() == tip
    assert not (wt / "docs" / "directives" / "D.md").exists()


def test_sibling_commits_already_on_the_base_are_not_carried(repo, tmp_path):
    """A sibling whose real commits are already reachable from the base has
    nothing stranded: no carry-over merge."""
    wt = _wt(repo, tmp_path, "directive/demo-x")
    _commit_file(wt, "real-work.txt", "work\n", "real work")
    run_git(repo, "worktree", "remove", "--force", str(wt))
    run_git(repo, "worktree", "prune")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "landed", "directive/demo-x")
    wt = _wt(repo, tmp_path, "directive/demo-x-r2")
    tip = run_git(repo, "rev-parse", "directive/demo-x-r2").strip()

    result = branch_sync.resync(repo, wt, "directive/demo-x-r2", "main", None)

    assert result.ok and result.note == ""
    assert run_git(repo, "rev-parse", "directive/demo-x-r2").strip() == tip


def test_a_carry_over_code_conflict_aborts(repo, tmp_path):
    """A sibling merge that conflicts on a real file is not resolvable
    bookkeeping either: abort the carry-over merge, ok=False, clean worktree."""
    _commit_file(repo, "shared.txt", "base\n", "seed shared")
    wt = _wt(repo, tmp_path, "directive/demo-x")
    _commit_file(wt, "shared.txt", "sibling side\n", "sibling edit")
    run_git(repo, "worktree", "remove", "--force", str(wt))
    run_git(repo, "worktree", "prune")
    wt = _wt(repo, tmp_path, "directive/demo-x-r2")
    _commit_file(wt, "shared.txt", "r2 side\n", "r2 edit")
    tip = run_git(repo, "rev-parse", "directive/demo-x-r2").strip()

    result = branch_sync.resync(repo, wt, "directive/demo-x-r2", "main", None)

    assert not result.ok
    assert result.note == ("stale branch: code conflicts with "
                           "directive/demo-x: shared.txt")
    assert run_git(wt, "status", "--porcelain") == ""
    assert run_git(repo, "rev-parse", "directive/demo-x-r2").strip() == tip


def test_a_not_ok_verdict_refuses_without_touching_the_worktree(repo, tmp_path):
    wt = _wt(repo, tmp_path, "directive/demo-x")
    tip = run_git(repo, "rev-parse", "directive/demo-x").strip()
    verdict = stale.StaleVerdict(ok=False, behind=9, tip=tip,
                               reason="stale branch: code conflicts with main: a.py")

    result = branch_sync.resync(repo, wt, "directive/demo-x", "main", verdict)

    assert not result.ok
    assert result.note == "stale branch: code conflicts with main: a.py"
    assert run_git(repo, "rev-parse", "directive/demo-x").strip() == tip


def test_a_dirty_worktree_is_left_alone(repo, tmp_path):
    """Only tracked modifications block the resync: an uncommitted edit to a
    file git manages could be lost by the merge, so the worktree stays put."""
    wt = _wt(repo, tmp_path, "directive/demo-x")
    _commit_file(repo, "m1.txt", "1\n", "main 1")
    (wt / "README.md").write_text("unsaved edits\n", encoding="utf-8")

    result = branch_sync.resync(repo, wt, "directive/demo-x", "main", None)

    assert result.ok
    assert result.note == ("not resynced: the reused worktree has "
                           "uncommitted tracked changes")
    assert not (wt / "m1.txt").exists()


def test_an_untracked_only_worktree_still_resyncs(repo, tmp_path):
    """The 2026-10-10 drain relaunch: the harness's own .devin-scratch/ was the
    only thing in the reused worktree and the bare porcelain read it as dirty.
    A merge can never lose an untracked file - git refuses to overwrite one and
    _merge already reports that - so untracked alone must not block the resync."""
    wt = _wt(repo, tmp_path, "directive/demo-x")
    _commit_file(repo, "m1.txt", "1\n", "main 1")
    scratch = wt / ".devin-scratch" / "tmp"
    scratch.mkdir(parents=True)
    (scratch / "note.txt").write_text("left behind\n", encoding="utf-8")

    result = branch_sync.resync(repo, wt, "directive/demo-x", "main", None)

    assert result.ok
    assert result.note == ("resynced: merged main into directive/demo-x "
                           "(1 commit(s), clean)")
    assert (wt / "m1.txt").exists()
    assert (scratch / "note.txt").exists()


def test_no_worktree_means_nothing_to_do(repo, tmp_path):
    run_git(repo, "branch", "directive/demo-x")
    result = branch_sync.resync(repo, tmp_path / "missing-wt",
                                "directive/demo-x", "main", None)
    assert result.ok and result.note == ""
