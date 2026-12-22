"""Dead-run WIP checkpoint: dead_run_wip.checkpoint and its tick wiring.

Before a dead run's row Blocks, its worktree is committed (handoff._commit_wip)
and its HEAD is pushed to refs/heads/wip/<slug> on origin - so uncommitted work
AND local-only commits (the ffd3047e shape) survive the machine, and the Blocked
note names where they went. The directive branch's own push
(kill._push_existing) may also create a directive/ ref on the canonical remote
when the remote never saw the branch (2026-10-26 rollback-hardening directive).
"""

from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import dead_run_wip, pushing, tick
from tests_loop.test_tick import (NOW, _dead_run, _devin_record, _devin_store,
                                  _salvage_repo, d, fake_deps, run_git, settings)


def _seams(wt_root, git=None, push=None):
    """Fake seams in the _salvage_dead_worktree shape: worktrees_root, git, push."""
    return SimpleNamespace(
        worktrees_root=lambda: wt_root,
        git=git or (lambda repo, *a: (0, "")),
        push=push or (lambda repo, url, refspec, gh_user=None: (True, "")))


def _dirty_git(sha="abc123def456"):
    """A git seam answering the checkpoint's calls for a dirty worktree."""
    def git(repo, *args):
        if args[:2] == ("status", "--porcelain"):
            return 0, " M work.txt\n"
        if args[0] == "rev-parse":
            return 0, f"{sha}\n"
        if args[0] == "ls-remote":
            return 0, ""
        return 0, ""
    return git


# --- the module ---------------------------------------------------------------

def test_a_dirty_worktree_commits_and_pushes_to_wip(tmp_path, monkeypatch):
    """A dead run's uncommitted work with no remote branch: committed, then the
    worktree HEAD lands on wip/<slug>. The directive branch itself is pushed
    too - _push_existing creates a directive/ ref on the canonical remote the
    remote never saw (2026-10-26 directive), so no autosave is commit-only."""
    s = settings(tmp_path)
    repo, wt = _salvage_repo(tmp_path, monkeypatch, s.workspace)
    (wt / "the-work.txt").write_text("unsaved\n", encoding="utf-8")

    res = dead_run_wip.checkpoint(s, "R", "D.md", "directive/r-d", NOW)

    sha = run_git(wt, "rev-parse", "HEAD").strip()
    assert res.wip_branch == "wip/r-d" and res.pushed and res.sha == sha
    assert res.note == f"wip/r-d@{sha[:7]} pushed"
    assert run_git(repo, "ls-remote", "origin", "refs/heads/wip/r-d").split()[0] == sha
    directive_sha = run_git(repo, "rev-parse", "directive/r-d").strip()
    assert run_git(repo, "ls-remote", "origin",
                   "refs/heads/directive/r-d").split()[0] == directive_sha


def test_a_clean_worktree_with_an_unpushed_commit_is_checkpointed(tmp_path, monkeypatch):
    """The ffd3047e case: nothing dirty, but HEAD holds a commit origin's copy
    of the branch lacks - checkpointed even though the tree was clean."""
    s = settings(tmp_path)
    repo, wt = _salvage_repo(tmp_path, monkeypatch, s.workspace)
    (wt / "done.txt").write_text("committed\n", encoding="utf-8")
    run_git(wt, "add", ".")
    run_git(wt, "commit", "-q", "-m", "salvage")

    res = dead_run_wip.checkpoint(s, "R", "D.md", "directive/r-d", NOW)

    sha = run_git(wt, "rev-parse", "HEAD").strip()
    assert res.pushed and res.sha == sha
    assert res.note == f"wip/r-d@{sha[:7]} pushed"
    assert run_git(repo, "ls-remote", "origin", "refs/heads/wip/r-d").split()[0] == sha


def test_a_clean_pushed_worktree_checkpoints_nothing(tmp_path, monkeypatch):
    """Nothing dirty and HEAD already on origin/<branch>: nothing to do, no
    note, and no wip ref appears on origin."""
    s = settings(tmp_path)
    repo, wt = _salvage_repo(tmp_path, monkeypatch, s.workspace)
    run_git(repo, "push", "-q", "origin", "directive/r-d")

    res = dead_run_wip.checkpoint(s, "R", "D.md", "directive/r-d", NOW)

    assert res.note == "" and not res.pushed
    assert not run_git(repo, "ls-remote", "origin", "refs/heads/wip/r-d").split()


def test_a_refused_wip_push_reports_not_pushed(tmp_path):
    wt = tmp_path / "wt-root" / "R--r-d"
    wt.mkdir(parents=True)
    pushes = []
    res = dead_run_wip.checkpoint(
        settings(tmp_path), "R", "D.md", "directive/r-d", NOW,
        _seams(tmp_path / "wt-root", git=_dirty_git(),
               push=lambda *a: pushes.append(a) or (False, "denied: read-only")))
    assert not res.pushed and res.sha == "abc123def456"
    assert res.note == "wip committed abc123d, NOT pushed: denied: read-only"
    # The directive-branch autosave push is attempted first (it may create a
    # directive/ ref on the canonical remote); the wip push is refused.
    repo_root = tmp_path / "ws" / "R"
    assert pushes == [
        (repo_root, "origin",
         "refs/heads/directive/r-d:refs/heads/directive/r-d", None),
        (wt, "origin", "HEAD:refs/heads/wip/r-d", None)]


def test_a_missing_worktree_says_so(tmp_path):
    res = dead_run_wip.checkpoint(
        settings(tmp_path), "R", "D.md", "directive/r-d", NOW,
        _seams(tmp_path / "wt-root"))
    assert res.note == "no worktree to checkpoint"
    assert res.sha is None and not res.pushed


def test_no_branch_means_nothing_to_checkpoint(tmp_path):
    res = dead_run_wip.checkpoint(settings(tmp_path), "R", "D.md", None, NOW,
                                  _seams(tmp_path))
    assert res == dead_run_wip.Checkpoint(None, None, False, "")


def test_a_branch_that_would_escape_wip_pushes_nothing(tmp_path):
    """The refspec is built by hand, so a slug carrying '..' is refused before
    the push seam is even called."""
    wt = tmp_path / "wt-root" / "R--bad..x"
    wt.mkdir(parents=True)
    pushes = []
    res = dead_run_wip.checkpoint(
        settings(tmp_path), "R", "D.md", "directive/bad..x", NOW,
        _seams(tmp_path / "wt-root", git=_dirty_git(),
               push=lambda *a: pushes.append(a) or (True, "")))
    assert not res.pushed and res.wip_branch is None and pushes == []
    assert "NOT pushed" in res.note


def test_the_wip_ref_only_accepts_safe_refname_tails():
    assert dead_run_wip._wip_ref("ok-name") == "refs/heads/wip/ok-name"
    assert dead_run_wip._wip_ref("nested/x") == "refs/heads/wip/nested/x"
    for bad in ("", "..", "../x", "a..b", "a:b", "a b", "-x", ".x", "x/", "x.",
                "x.lock", "a//b", "a@{b}", "a?b", "a*b", "a[b", "a\\b"):
        assert dead_run_wip._wip_ref(bad) is None


# --- the tick wiring ------------------------------------------------------------

def test_a_dead_pids_dirty_worktree_is_checkpointed_to_wip(tmp_path, monkeypatch):
    s, seen = settings(tmp_path), {}
    _devin_store(tmp_path, monkeypatch)
    repo, wt = _salvage_repo(tmp_path, monkeypatch, s.workspace)
    (wt / "the-work.txt").write_text("unsaved\n", encoding="utf-8")
    deps = _dead_run([d("R", "D.md", "In progress", branch="directive/r-d")], seen)

    out = tick.queue_maintenance(s, deps, NOW, 0)

    sha = run_git(wt, "rev-parse", "HEAD").strip()
    assert out["blocked"] == ["R/D.md"]
    assert seen["args"] == ("R", "D.md", "Blocked", "In progress")
    assert f"wip/r-d@{sha[:7]} pushed" in seen["kw"]["note"]
    assert run_git(repo, "ls-remote", "origin", "refs/heads/wip/r-d").split()[0] == sha


def test_the_wip_segment_survives_the_note_cap(tmp_path, monkeypatch):
    """A bloated diagnosis truncates, never the wip segment."""
    s, seen = settings(tmp_path), {}
    _devin_store(tmp_path, monkeypatch)
    repo, wt = _salvage_repo(tmp_path, monkeypatch, s.workspace)
    (wt / "the-work.txt").write_text("unsaved\n", encoding="utf-8")
    deps = _dead_run([d("R", "D.md", "In progress", branch="directive/r-d")], seen)
    deps.diagnose_run = lambda repo, file, path: "a very long cause " * 40

    out = tick.queue_maintenance(s, deps, NOW, 0)

    sha = run_git(wt, "rev-parse", "HEAD").strip()
    note = seen["kw"]["note"]
    assert out["blocked"] == ["R/D.md"]
    assert len(note) <= 300 and note.endswith(f"wip/r-d@{sha[:7]} pushed")


def test_a_failed_push_still_blocks_and_says_not_pushed(tmp_path, monkeypatch):
    s, seen = settings(tmp_path), {}
    _devin_store(tmp_path, monkeypatch)
    repo, wt = _salvage_repo(tmp_path, monkeypatch, s.workspace)
    (wt / "the-work.txt").write_text("unsaved\n", encoding="utf-8")
    deps = _dead_run([d("R", "D.md", "In progress", branch="directive/r-d")], seen)
    monkeypatch.setattr(pushing, "push", lambda *a, **k: (False, "denied: read-only"))

    out = tick.queue_maintenance(s, deps, NOW, 0)

    sha = run_git(wt, "rev-parse", "HEAD").strip()
    assert out["blocked"] == ["R/D.md"]
    assert f"wip committed {sha[:7]}, NOT pushed: denied: read-only" in seen["kw"]["note"]
    assert not run_git(repo, "ls-remote", "origin", "refs/heads/wip/r-d").split()


def test_the_devin_supervisor_path_checkpoints_too(tmp_path, monkeypatch):
    """The terminal-verdict path used to Block with 'the worktree holds
    uncommitted files' and leave them there; it now checkpoints first."""
    s, seen = settings(tmp_path), {}
    _devin_store(tmp_path, monkeypatch)
    repo, wt = _salvage_repo(tmp_path, monkeypatch, s.workspace)
    (wt / "the-work.txt").write_text("unsaved\n", encoding="utf-8")
    deps = fake_deps([d("R", "D.md", "In progress", branch="directive/r-d")], [])
    deps.last_runs = lambda: {("r", "d.md"): {"pid": 1}}
    deps.pid_alive = lambda pid: False
    deps.set_status = lambda *a, **k: seen.update(args=a, kw=k) or {}
    _devin_record(tmp_path, state="failed_verification", note="check exited 1")

    out = tick.queue_maintenance(s, deps, NOW, 0)

    sha = run_git(wt, "rev-parse", "HEAD").strip()
    assert seen["args"] == ("R", "D.md", "Blocked", "In progress")
    assert "check exited 1" in seen["kw"]["note"]
    assert f"wip/r-d@{sha[:7]} pushed" in seen["kw"]["note"]
    assert run_git(repo, "ls-remote", "origin", "refs/heads/wip/r-d").split()[0] == sha


def test_a_merged_dead_run_surfaces_without_a_checkpoint(tmp_path, monkeypatch):
    """Review via _merged_review first, exactly as before: a branch already on
    main needs no wip branch and the worktree stays untouched."""
    s, seen = settings(tmp_path), {}
    _devin_store(tmp_path, monkeypatch)
    repo, wt = _salvage_repo(tmp_path, monkeypatch, s.workspace)
    (wt / "the-work.txt").write_text("unsaved\n", encoding="utf-8")
    deps = _dead_run([d("R", "D.md", "In progress", assigned="claude",
                        branch="directive/r-d")], seen)
    deps.service = SimpleNamespace(merged_branch_sha=lambda repo, file: "abc123")
    deps.set_status = lambda *a, **k: seen.update(args=a, kw=k) or {"status": a[2]}

    out = tick.queue_maintenance(s, deps, NOW, 0)

    assert seen["args"] == ("R", "D.md", "Review", "In progress")
    assert out["surfaced"] == ["R/D.md"] and out["blocked"] == []
    assert not run_git(repo, "ls-remote", "origin", "refs/heads/wip/r-d").split()
    assert (wt / "the-work.txt").exists()


def test_a_crash_in_the_checkpoint_still_blocks(tmp_path, monkeypatch):
    """Best-effort means exactly that: a checkpoint that raises changes nothing
    about the Block but its note segment."""
    s, seen = settings(tmp_path), {}
    _devin_store(tmp_path, monkeypatch)
    deps = _dead_run([d("R", "D.md", "In progress", branch="directive/r-d")], seen)
    monkeypatch.setattr(dead_run_wip, "checkpoint", lambda *a, **k: 1 / 0)

    out = tick.queue_maintenance(s, deps, NOW, 0)

    assert out["blocked"] == ["R/D.md"]
    assert "pid 1 is gone" in seen["kw"]["note"]
