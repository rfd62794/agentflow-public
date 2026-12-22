"""The pre-dispatch staleness/conflict gate (agentflow_loop.stale).

A reused directive branch that is hundreds of commits behind its base - or that
conflicts with it - must never be redispatched (Self_Propel_Defaults ran that
way on 2026-09-25). The gate answers with plumbing only: rev-list for the
behind-count, merge-tree --write-tree for the clean/conflict verdict.
"""

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import stale


def run_git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=test",
         "-c", "user.email=test@example.com", *args],
        check=True, capture_output=True, text=True)
    return result.stdout


def _git(repo, *args, env=None) -> tuple[int, str]:
    """The (code, output) seam shape stale.behind_and_conflicts expects."""
    try:
        r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                           text=True, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""
    return r.returncode, (r.stdout + r.stderr).strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "ws" / "DemoRepo"
    root.mkdir(parents=True)
    run_git(tmp_path, "init", "-q", "-b", "main", str(root))
    (root / "README.md").write_text("demo\n", encoding="utf-8")
    (root / "shared.txt").write_text("original\n", encoding="utf-8")
    run_git(root, "add", ".")
    run_git(root, "commit", "-q", "-m", "init")
    bare = tmp_path / "origin.git"
    run_git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    run_git(root, "remote", "add", "origin", str(bare))
    run_git(root, "push", "-q", "-u", "origin", "main")
    return root


def _advance_main(repo: Path, n: int) -> None:
    """N commits on main (then pushed), each a distinct file so nothing conflicts."""
    for i in range(n):
        (repo / f"main-work-{i}.txt").write_text(f"change {i}\n", encoding="utf-8")
        run_git(repo, "add", f"main-work-{i}.txt")
        run_git(repo, "commit", "-q", "-m", f"main work {i}")
    run_git(repo, "push", "-q", "origin", "main")


def _branch_with_commit(repo: Path, branch: str, name="branch-work.txt",
                        text="work\n", start="main") -> None:
    """A directive branch with one commit of its own, made in a throwaway
    worktree so the fixture checkout never leaves main."""
    run_git(repo, "branch", branch, start)
    wt = repo.parent / "wt"
    run_git(repo, "worktree", "add", "-q", str(wt), branch)
    try:
        (wt / name).write_text(text, encoding="utf-8")
        run_git(wt, "add", name)
        run_git(wt, "commit", "-q", "-m", "branch work")
    finally:
        run_git(repo, "worktree", "remove", "--force", str(wt))


def test_a_branch_within_max_behind_is_ok(repo):
    _branch_with_commit(repo, "directive/demo-x")
    _advance_main(repo, 3)
    verdict = stale.behind_and_conflicts(repo, "directive/demo-x", "main", max_behind=200)
    assert verdict.ok and verdict.behind == 3 and verdict.conflicts == []


def test_a_branch_past_max_behind_is_still_ok(repo):
    """Distance alone no longer blocks: the resync merge brings a clean branch
    current no matter how far behind it sits (max_behind survives only as the
    lint warning's threshold - the 2026-09-30 bounce pattern was approved
    branches rotting while dispatch waited on slots)."""
    _branch_with_commit(repo, "directive/demo-x")
    _advance_main(repo, 5)
    verdict = stale.behind_and_conflicts(repo, "directive/demo-x", "main", max_behind=4)
    assert verdict.ok and verdict.behind == 5 and verdict.reason == ""


def test_a_real_conflict_is_named_in_the_reason(repo):
    run_git(repo, "checkout", "-q", "-b", "directive/demo-x")
    (repo / "shared.txt").write_text("branch side\n", encoding="utf-8")
    run_git(repo, "commit", "-q", "-am", "branch edit")
    run_git(repo, "checkout", "-q", "main")
    (repo / "shared.txt").write_text("main side\n", encoding="utf-8")
    run_git(repo, "commit", "-q", "-am", "main edit")
    verdict = stale.behind_and_conflicts(repo, "directive/demo-x", "main")
    assert not verdict.ok
    assert verdict.conflicts == ["shared.txt"]
    assert verdict.reason == "stale branch: code conflicts with main: shared.txt"


def _directive_conflict(repo: Path, branch_text: str, main_text: str) -> None:
    """Both sides edit docs/directives/Demo.md: branch from main's committed
    version, then main edits it again."""
    d = repo / "docs" / "directives"
    d.mkdir(parents=True, exist_ok=True)
    (d / "Demo.md").write_text("# Demo\n\nqueued\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "directive file")
    run_git(repo, "checkout", "-q", "-b", "directive/demo-x")
    (d / "Demo.md").write_text(branch_text, encoding="utf-8")
    run_git(repo, "commit", "-q", "-am", "branch edit")
    run_git(repo, "checkout", "-q", "main")
    (d / "Demo.md").write_text(main_text, encoding="utf-8")
    run_git(repo, "commit", "-q", "-am", "main edit")


def test_a_queue_only_conflict_stays_ok_and_names_the_files(repo):
    """A conflict set entirely under docs/directives/ is bookkeeping churn -
    the queue block is rewritten on every status write - so the verdict is ok
    and queue_only_conflicts tells the resync merge what to take from the base."""
    _directive_conflict(repo,
                        "# Demo\n\nin progress\n",   # branch's write
                        "# Demo\n\nblocked\n")       # main's write
    verdict = stale.behind_and_conflicts(repo, "directive/demo-x", "main")
    assert verdict.ok
    assert verdict.conflicts == ["docs/directives/Demo.md"]
    assert verdict.queue_only_conflicts == ["docs/directives/Demo.md"]


def test_a_mixed_conflict_blocks_with_the_full_list(repo):
    """One non-queue path in the conflict set makes it a code conflict: blocked,
    and every conflicted path is named - not truncated."""
    d = repo / "docs" / "directives"
    d.mkdir(parents=True, exist_ok=True)
    (d / "Demo.md").write_text("# Demo\n\nqueued\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "directive file")
    run_git(repo, "checkout", "-q", "-b", "directive/demo-x")
    (d / "Demo.md").write_text("# Demo\n\nbranch side\n", encoding="utf-8")
    (repo / "shared.txt").write_text("branch side\n", encoding="utf-8")
    run_git(repo, "commit", "-q", "-am", "branch edits")
    run_git(repo, "checkout", "-q", "main")
    (d / "Demo.md").write_text("# Demo\n\nmain side\n", encoding="utf-8")
    (repo / "shared.txt").write_text("main side\n", encoding="utf-8")
    run_git(repo, "commit", "-q", "-am", "main edits")
    verdict = stale.behind_and_conflicts(repo, "directive/demo-x", "main")
    assert not verdict.ok
    assert verdict.conflicts == ["docs/directives/Demo.md", "shared.txt"]
    assert verdict.reason == ("stale branch: code conflicts with main: "
                              "docs/directives/Demo.md, shared.txt")


def test_a_declared_self_base_is_measured_against_its_declared_ref(repo):
    """A non-blank Base branch equal to the branch's own name is a
    declaration that the branch IS its own landing branch (the
    work-lands-on-dev convention), not the Self_Propel omission: the gate
    measures against origin/<base> - or the bare base name when that remote
    ref is absent, as on this unpushed branch - never origin/<default>.
    Main moving 7 commits is then irrelevant to the verdict."""
    init_sha = run_git(repo, "rev-parse", "main").strip()
    _branch_with_commit(repo, "directive/demo-x", start=init_sha)
    _advance_main(repo, 7)
    verdict = stale.behind_and_conflicts(repo, "directive/demo-x", "directive/demo-x",
                                         max_behind=5)
    # The declared self-base self-measures against its own ref: 0 behind and
    # clean no matter how far origin/main moved.
    assert verdict.ok and verdict.behind == 0
    assert verdict.base_ref == "directive/demo-x"


def test_a_declared_self_base_holds_on_a_diverged_landing_branch(repo):
    """The ExampleMCP dev/dev shape: a declared self-base on a branch that
    legitimately diverged from the default branch. dev and main both edited
    shared.txt - a REAL conflict against origin/main, but the row declared
    base=dev, so the gate measures dev against origin/dev: 0 behind, clean,
    ok. Under the old substitution this fixture died
    `code conflicts with origin/main` (the negative-control reproduction)."""
    _branch_with_commit(repo, "dev", name="shared.txt", text="dev side\n")
    run_git(repo, "push", "-q", "origin", "dev")
    (repo / "shared.txt").write_text("main side\n", encoding="utf-8")
    run_git(repo, "commit", "-q", "-am", "main edit")
    run_git(repo, "push", "-q", "origin", "main")
    verdict = stale.behind_and_conflicts(repo, "dev", "dev")
    assert verdict.ok
    assert verdict.behind == 0 and verdict.conflicts == []
    assert verdict.base_ref == "origin/dev"
    assert "origin/main" not in verdict.reason


def test_a_declared_self_base_falls_back_to_the_bare_base_name(repo):
    """A declared self-base whose branch was never pushed has no
    origin/<base> to measure against: the comparison falls back to the bare
    `dev` name (a self-measure: 0 behind, clean) - it does NOT reach for
    origin/<default>."""
    _branch_with_commit(repo, "dev")
    verdict = stale.behind_and_conflicts(repo, "dev", "dev")
    assert verdict.ok and verdict.behind == 0
    assert verdict.base_ref == "dev"


def test_a_blank_base_keeps_the_default_branch_substitution(repo):
    """A blank Base branch is an omission, not a declaration: the
    default-branch safety net (the Self_Propel false-positive catch) still
    applies and measures against origin/<default>."""
    _branch_with_commit(repo, "directive/demo-x")
    _advance_main(repo, 7)
    verdict = stale.behind_and_conflicts(repo, "directive/demo-x", "")
    assert verdict.ok and verdict.behind == 7
    assert verdict.base_ref == "origin/main"


def test_base_at_the_branchs_own_commit_is_degenerate_too(repo):
    """A differently-named base resolving to the same sha is the same false
    positive by a different road."""
    tip = run_git(repo, "rev-parse", "main").strip()
    _branch_with_commit(repo, "directive/demo-x")
    run_git(repo, "branch", "self-base", "directive/demo-x")
    _advance_main(repo, 6)
    # `self-base` == the branch tip: comparing against it is a self-diff.
    verdict = stale.behind_and_conflicts(repo, "directive/demo-x", "self-base",
                                         max_behind=4)
    assert verdict.ok and verdict.behind == 6
    assert tip != run_git(repo, "rev-parse", "main").strip()


def test_a_git_failure_holds_the_gate(repo):
    """A gate that cannot answer must hold: any failed git call is ok=False,
    never ok-by-default."""
    def git(repo_root, *args, env=None):
        if args[0] == "rev-list":
            return 128, "fatal: bad revision"
        return _git(repo_root, *args, env=env)
    _branch_with_commit(repo, "directive/demo-x")
    verdict = stale.behind_and_conflicts(repo, "directive/demo-x", "main",
                                         seams=SimpleNamespace(git=git))
    assert not verdict.ok and "rev-list" in verdict.reason


def test_a_merge_tree_failure_holds_the_gate(repo):
    def git(repo_root, *args, env=None):
        if args[0] == "merge-tree":
            return 128, "fatal: exploded"
        return _git(repo_root, *args, env=env)
    _branch_with_commit(repo, "directive/demo-x")
    verdict = stale.behind_and_conflicts(repo, "directive/demo-x", "main",
                                         seams=SimpleNamespace(git=git))
    assert not verdict.ok and "merge-tree" in verdict.reason


def test_a_missing_base_ref_holds_the_gate(repo):
    _branch_with_commit(repo, "directive/demo-x")
    verdict = stale.behind_and_conflicts(repo, "directive/demo-x", "no-such-ref")
    assert not verdict.ok and "stale check failed" in verdict.reason


def test_a_stale_local_ref_is_measured_by_the_remote_tip_not_itself(repo, tmp_path):
    """2026-09-27, Tower: a local `directive/*` ref an old worktree left behind
    gave the gate a stale sha - the branch had long since moved on origin, but
    this checkout's own `refs/heads/directive/demo-x` never saw it (no worktree
    checked it out again to fast-forward it, and nothing here ever fetches a
    branch ref, only `origin/main`). The gate must measure the branch through
    the same canonical/remote-tracking resolution every other queue decision
    uses (store.resolved_branch_ref), never the bare local name."""
    _branch_with_commit(repo, "directive/demo-x")
    run_git(repo, "push", "-q", "origin", "directive/demo-x")
    local_tip = run_git(repo, "rev-parse", "directive/demo-x").strip()

    # A peer install (a real second clone - not this checkout) pushes one more
    # commit to the branch on origin. This checkout's own `directive/demo-x`
    # never moves - exactly what an old, never-refreshed worktree ref looks
    # like from here.
    peer = tmp_path / "peer"
    run_git(tmp_path, "clone", "-q", str(tmp_path / "origin.git"), str(peer))
    run_git(peer, "checkout", "-q", "directive/demo-x")
    (peer / "peer-work.txt").write_text("peer\n", encoding="utf-8")
    run_git(peer, "add", "peer-work.txt")
    run_git(peer, "commit", "-q", "-m", "peer work")
    run_git(peer, "push", "-q", "origin", "directive/demo-x")

    # Fetching only ever updates the remote-tracking ref, never the local
    # branch - the shape the bug report described.
    run_git(repo, "fetch", "-q", "origin")
    remote_tip = run_git(repo, "rev-parse", "origin/directive/demo-x").strip()
    assert remote_tip != local_tip
    assert run_git(repo, "rev-parse", "directive/demo-x").strip() == local_tip

    _advance_main(repo, 3)
    verdict = stale.behind_and_conflicts(repo, "directive/demo-x", "main", max_behind=200)

    assert verdict.ok
    assert verdict.tip == remote_tip                # not local_tip
