"""review_worktrees: reap of <repo>--<review-name> trees once their PR merges
or closes (Review_Worktree_Reaper_Directive.md). Hermetic: fabricated .git
files + FakeGit/FakeGh seams - never a real git, gh, process or config."""

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import janitor

NOW = datetime(2026, 10, 12, 15, 0, 0, tzinfo=timezone.utc)
LIVE = {"enabled": True, "dry_run": False, "kinds": {"review_worktrees": True}}
_DEFAULTS = ("origin/HEAD", "origin/main", "origin/master")


def settings(tmp_path, janitor_cfg=None, protected=frozenset()):
    return SimpleNamespace(state_dir=tmp_path / "sd",
                           workspace=tmp_path / "ws",     # created by repo_dir
                           protected=protected, janitor=janitor_cfg or {})


class FakeGit:
    """Answerable git: `status` and `branch -r` come from the ctor; merge-base
    onto a default-branch name answers `merged`, onto any other ref `pushed`.
    Every argv is recorded - `worktree remove`/`prune` never execute."""

    def __init__(self, status=(0, ""), remotes="  origin/x\n",
                 pushed=True, merged=True, remove=(0, "")):
        self.calls = []
        self.status, self.remotes = status, remotes
        self.pushed, self.merged, self.remove = pushed, merged, remove

    def __call__(self, repo, *args):
        self.calls.append((str(repo),) + tuple(args))
        if args[0] == "status":
            return self.status
        if args[:2] == ("branch", "-r"):
            return 0, self.remotes
        if args[:2] == ("merge-base", "--is-ancestor"):
            if args[3] in _DEFAULTS:
                return (0, "") if self.merged else (1, "")
            return (0, "") if self.pushed else (1, "")
        if args[:2] == ("worktree", "remove"):
            return self.remove
        return 0, ""

    def worktree_calls(self, *verbs):
        return [c for c in self.calls if c[1:2] == ("worktree",)
                and (not verbs or c[2:3] and c[2] in verbs)]


class FakeGh:
    """seams.gh: answers `gh pr view <N>` from the ctor; calls recorded."""

    def __init__(self, out="MERGED", code=0, listed="MERGED"):
        self.calls = []
        self.out, self.code, self.listed = out, code, listed

    def __call__(self, repo, *args):
        self.calls.append((str(repo),) + tuple(args))
        if args[:2] == ("pr", "list"):          # the branch-only PR record
            return 0, self.listed
        return self.code, self.out


def proc(pid, name, cmdline=""):
    return {"pid": pid, "ppid": 1, "name": name,
            "created": (NOW - timedelta(hours=3)).timestamp(), "cmdline": cmdline}


def seams(tmp_path, *, git=None, gh=None, procs=None, protected=()):
    root = tmp_path / "wt"
    root.mkdir(exist_ok=True)
    if procs is None:                              # a readable, benign table
        procs = [proc(1, "System", "system idle")]
    return SimpleNamespace(
        worktrees_root=lambda: root, git=git or FakeGit(), gh=gh or FakeGh(),
        pid_alive=lambda pid: False, list_processes=lambda: list(procs),
        is_protected=lambda r: r in protected,
        repos=lambda: [], temp_root=lambda: tmp_path / "temp")


def repo_dir(tmp_path, name="Repo") -> Path:
    r = tmp_path / "ws" / name
    (r / ".git").mkdir(parents=True, exist_ok=True)
    return r


def worktree(root: Path, rdir: Path, name: str, *, admin=True, hours_old=3) -> Path:
    """Fake linked worktree: `<root>/<name>` holding a .git FILE at
    <repo>/.git/worktrees/<name>; admin=False orphans it."""
    d = root / name
    d.mkdir(parents=True)
    admin_dir = rdir / ".git" / "worktrees" / name
    if admin:
        admin_dir.mkdir(parents=True)
        (admin_dir / "HEAD").write_text("ref: refs/heads/x\n", encoding="utf-8")
        (admin_dir / "commondir").write_text("../..", encoding="utf-8")
        (admin_dir / "gitdir").write_text(str(d / ".git"), encoding="utf-8")
    (d / ".git").write_text(f"gitdir: {admin_dir}\n", encoding="utf-8")
    (d / "work.txt").write_text("the bulk", encoding="utf-8")
    t = (NOW - timedelta(hours=hours_old)).timestamp()
    os.utime(d, (t, t))
    return d


def _age(d: Path, hours: float) -> None:
    """Edits bump the dir mtime; put it back to `hours` old."""
    t = (NOW - timedelta(hours=hours)).timestamp()
    os.utime(d, (t, t))


def run(st, sm, now=NOW, **kw):
    return janitor.janitor_pass(st, now, kinds=frozenset({"review_worktrees"}),
                                seams=sm, **kw)


def made(tmp_path, name="Repo--pr42-review", *, admin=True, hours_old=3,
         git=None, gh=None, repo_name="Repo", protected=()):
    rdir = repo_dir(tmp_path, name=repo_name)
    st = settings(tmp_path, LIVE, protected=protected)
    sm = seams(tmp_path, git=git, gh=gh, protected=protected)
    d = worktree(sm.worktrees_root(), rdir, name, admin=admin, hours_old=hours_old)
    return st, sm, d, rdir


@pytest.mark.parametrize("state", ["MERGED", "CLOSED"])
def test_a_terminal_clean_pushed_worktree_is_reaped(tmp_path, state):
    st, sm, d, rdir = made(tmp_path, gh=FakeGh(out=state))
    dispatch = worktree(sm.worktrees_root(), rdir, "Repo--thing-directive")
    out = run(st, sm)
    assert not d.exists() and any("deleted" in r for r in out["reaped"])
    assert dispatch.exists() and len(out["candidates"]) == 1  # dispatch: ignored
    calls = sm.git.worktree_calls("remove", "prune")
    assert any(c[1:3] == ("worktree", "remove") and str(d) in c[-1] for c in calls)
    assert any(c[1:3] == ("worktree", "prune") and c[0] == str(rdir) for c in calls)
    cand = out["candidates"][0]
    assert cand["class"] == "reapable" and cand["pr"] == 42 and cand["bytes"] > 0
    assert cand["state"] == state
    assert sm.gh.calls[0][0] == str(rdir) and sm.gh.calls[0][1:3] == ("pr", "view")


@pytest.mark.parametrize("merged,reaped,tag", [
    (True, True, "branch merged"), (False, False, "branch not merged")])
def test_a_branch_tied_tree(tmp_path, merged, reaped, tag):
    st, sm, d, _ = made(tmp_path, name="Repo--skill-premerge",
                        git=FakeGit(merged=merged))
    out = run(st, sm)
    assert d.exists() != reaped
    assert any(tag in r for r in out["reaped" if reaped else "skipped"])
    assert all(c[1:3] == ("pr", "list") for c in sm.gh.calls)  # never `pr view`


def test_an_open_pr_past_max_age_reaps_on_the_time_fallback(tmp_path):
    st, sm, d, _ = made(tmp_path, gh=FakeGh(out="OPEN"), hours_old=100)
    out = run(st, sm)
    assert not d.exists() and any("age 100h" in r for r in out["reaped"])


def test_an_orphan_holding_only_the_git_file_and_junk_is_reaped(tmp_path):
    st, sm, d, _ = made(tmp_path, admin=False)
    (d / "work.txt").unlink()
    (d / "__pycache__").mkdir()
    (d / "__pycache__" / "x.pyc").write_text("c")
    (d / ".venv").mkdir()
    _age(d, 3)
    out = run(st, sm)
    assert not d.exists() and any("orphan" in r for r in out["reaped"])
    assert not sm.git.worktree_calls()         # nothing registered: no git calls


@pytest.mark.parametrize("extra", ["notes.txt", "src", ".env", "node_modules.txt"])
def test_an_orphan_holding_real_content_is_kept_and_reported(tmp_path, extra):
    st, sm, d, _ = made(tmp_path, admin=False, hours_old=100)   # merged AND stale
    (d / "work.txt").unlink()
    if "." in extra:
        (d / extra).write_text("uncommitted")
    else:
        (d / extra).mkdir()
    _age(d, 100)
    out = run(st, sm)
    assert d.exists() and (d / extra).exists() and not out["reaped"]
    assert any("report only" in r for r in out["reported"])
    assert not sm.git.worktree_calls()


def test_an_orphan_with_a_real_file_is_kept_even_when_the_pr_merged(tmp_path):
    st, sm, d, _ = made(tmp_path, admin=False)       # work.txt = the bulk
    out = run(st, sm)
    assert d.exists() and not out["reaped"] and out["reported"]


def test_a_branch_only_orphan_is_report_only(tmp_path):
    st, sm, d, _ = made(tmp_path, name="Repo--skill-premerge", admin=False,
                        hours_old=100)
    (d / "work.txt").unlink()
    _age(d, 100)
    out = run(st, sm)
    assert d.exists() and not out["reaped"]


@pytest.mark.parametrize("gh,hours,tag", [
    (FakeGh(out="OPEN"), 3, "pr 42 OPEN"),      # not terminal, not old enough
    (FakeGh(), 0.2, "young")])                  # terminal but < min_age_minutes
def test_a_not_old_enough_tree_is_kept(tmp_path, gh, hours, tag):
    st, sm, d, _ = made(tmp_path, gh=gh, hours_old=hours)
    out = run(st, sm)
    assert d.exists() and any(tag in s for s in out["skipped"])


def test_gh_failure_is_a_keep_even_past_max_age(tmp_path):
    st, sm, d, _ = made(tmp_path, gh=FakeGh(out="", code=1), hours_old=100)
    out = run(st, sm)
    assert d.exists() and any("gh state unreadable" in s for s in out["skipped"])


@pytest.mark.parametrize("git,tag", [
    (FakeGit(status=(0, " M file.py\n")), "dirty"), (FakeGit(remotes=""), "unpushed")])
def test_a_proof_failure_keeps_the_worktree(tmp_path, git, tag):
    st, sm, d, _ = made(tmp_path, git=git)
    out = run(st, sm)
    assert d.exists() and any(tag in s for s in out["skipped"])


def test_a_held_worktree_is_kept(tmp_path):
    st, sm, d, _ = made(tmp_path)
    sm.list_processes = lambda: [proc(7, "python.exe", f"cd {d} && uv run x")]
    out = run(st, sm)
    assert d.exists() and any("in use" in s for s in out["skipped"])
    sm.list_processes = lambda: []                            # unreadable table
    out = run(st, sm)
    assert d.exists() and any("process list unavailable" in s for s in out["skipped"])


def test_a_protected_repo_is_kept(tmp_path):
    st, sm, d, _ = made(tmp_path, name="ProtectedApp--pr9-review",
                        repo_name="ProtectedApp",
                        protected={"ProtectedApp"})
    out = run(st, sm)
    assert d.exists() and any("protected repo" in s for s in out["skipped"])


def test_dry_run_deletes_nothing_and_calls_no_worktree_verb(tmp_path):
    st, sm, d, _ = made(tmp_path)
    out = run(st, sm, dry_run=True)
    assert d.exists() and any("would delete" in r for r in out["reaped"])
    assert not sm.git.worktree_calls()
    assert not (tmp_path / "sd" / "janitor.jsonl").exists()     # preview logs nothing


def test_max_per_pass_is_honored(tmp_path):
    rdir = repo_dir(tmp_path)
    st = settings(tmp_path, {**LIVE, "caps": {"max_per_pass": 1}})
    sm = seams(tmp_path)
    a = worktree(sm.worktrees_root(), rdir, "Repo--pr1-review")
    b = worktree(sm.worktrees_root(), rdir, "Repo--pr2-review")
    out = run(st, sm)
    assert not a.exists() and b.exists() and len(out["reaped"]) == 1
    assert any("max_per_pass reached" in s for s in out["skipped"])


def test_the_junction_venv_is_unlinked_and_its_target_survives(tmp_path):
    from directive_queue_mcp import venv_pool
    st, sm, d, _ = made(tmp_path)
    pool_venv = tmp_path / "state" / venv_pool.POOL_DIR / "Repo-abc" / ".venv"
    pool_venv.mkdir(parents=True)
    (pool_venv / "dep.py").write_text("x")
    assert venv_pool.link_venv(pool_venv, d)
    t = (NOW - timedelta(hours=3)).timestamp()   # linking bumps the dir's mtime
    os.utime(d, (t, t))                          # back to the 3h-old reapable age
    out = run(st, sm)
    assert not d.exists() and (pool_venv / "dep.py").is_file()


def test_the_tmp_root_is_scanned_too(tmp_path):
    rdir = repo_dir(tmp_path)
    st = settings(tmp_path, LIVE)
    sm = seams(tmp_path)
    wt = sm.worktrees_root()
    d = worktree(wt.parent / (wt.name + "-tmp"), rdir, "Repo--pr7-review")
    out = run(st, sm)
    assert not d.exists() and len(out["reaped"]) == 1


def test_the_kind_is_registered_and_off_by_default(tmp_path):
    assert "review_worktrees" in janitor.KINDS
    st, sm, d, _ = made(tmp_path)
    cfg = {"enabled": True, "dry_run": False, "kinds": {"review_worktrees": False}}
    out = run(settings(tmp_path, cfg), sm)
    assert d.exists()
    assert any("review_worktrees: disabled" in s for s in out["skipped"])


# --- the review-round (PR #866) safety tests -------------------------------------------


@pytest.mark.parametrize("status,tag", [
    ((0, "?? new_file.py\n"), "dirty"),                        # untracked work
    ((0, "!! .env\n"), "ignored file"),                        # ignored non-junk
    ((0, "!! .venv/\n?? scratch.txt\n"), "dirty"),             # junk hides nothing
    ((128, ""), "git unreadable")])
def test_untracked_or_ignored_real_files_keep_the_tree(tmp_path, status, tag):
    st, sm, d, _ = made(tmp_path, git=FakeGit(status=status), hours_old=100)
    out = run(st, sm)
    assert d.exists() and any(tag in s for s in out["skipped"])
    assert not sm.git.worktree_calls("remove")


def test_known_junk_alone_does_not_block_a_reap(tmp_path):
    st, sm, d, _ = made(tmp_path, git=FakeGit(status=(0, "!! .venv/\n!! __pycache__/\n")))
    out = run(st, sm)
    assert not d.exists() and out["reaped"]


def test_a_locked_worktree_is_kept_with_an_error_recorded(tmp_path):
    git = FakeGit(remove=(128, "fatal: cannot remove a locked working tree, "
                               "lock reason: mine"))
    st, sm, d, _ = made(tmp_path, git=git)
    out = run(st, sm)
    assert d.exists() and (d / "work.txt").is_file() and not out["reaped"]
    assert any("remove refused" in e and str(d) in e for e in out["errors"])


def test_any_git_remove_failure_keeps_the_tree(tmp_path):
    st, sm, d, _ = made(tmp_path, git=FakeGit(remove=(1, "error: boom")))
    out = run(st, sm)
    assert d.exists() and not out["reaped"]
    assert any("remove refused (1)" in e for e in out["errors"])


def test_git_remove_saying_not_a_working_tree_still_reaps_the_leftover(tmp_path):
    git = FakeGit(remove=(128, "fatal: 'x' is not a working tree"))
    st, sm, d, _ = made(tmp_path, git=git)
    out = run(st, sm)
    assert not d.exists() and out["reaped"] and not out["errors"]


def _link(target: Path, link: Path) -> None:
    try:
        os.symlink(target, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        import subprocess
        r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                           capture_output=True)
        if r.returncode != 0:
            pytest.skip("cannot create a symlink or junction here")


def test_a_worktree_entry_linked_outside_the_root_is_kept(tmp_path):
    st, sm, _, rdir = made(tmp_path, name="Repo--pr1-review")
    outside = worktree(tmp_path / "elsewhere", rdir, "Repo--pr42-review")
    _link(outside, sm.worktrees_root() / "Repo--pr42-review")
    out = run(st, sm)
    assert outside.exists() and (outside / "work.txt").is_file()
    assert any("Repo--pr42-review" in r and "never deleted" in r for r in out["reported"])


def test_a_path_outside_the_root_fails_the_containment_check(tmp_path):
    from agentflow_loop import janitor_review_worktrees as jrw
    root, other = tmp_path / "wt", tmp_path / "other"
    (root / "a").mkdir(parents=True)
    (other / "a").mkdir(parents=True)
    assert jrw._inside(root / "a", root)
    assert not jrw._inside(other / "a", root)
    assert not jrw._inside(root, root)


def test_a_worktrees_root_that_is_a_link_is_never_walked(tmp_path):
    rdir = repo_dir(tmp_path)
    real = tmp_path / "real-wt"
    d = worktree(real, rdir, "Repo--pr42-review")
    sm = seams(tmp_path)
    link = sm.worktrees_root()
    link.rmdir()
    _link(real, link)
    out = run(settings(tmp_path, LIVE), sm)
    assert d.exists() and not out["reaped"]
    assert any("root is a link" in e for e in out["errors"])


@pytest.mark.parametrize("name", ["Repo--skill-premerge", "Repo--daily-resync",
                                  "Repo--opm-review", "Repo--hs-merge"])
@pytest.mark.parametrize("hours", [3, 100])
@pytest.mark.parametrize("gh,why", [
    (FakeGh(listed=""), "no PR record"), (FakeGh(listed="OPEN"), "not closed/merged"),
    (FakeGh(listed="MERGED\nOPEN"), "not closed/merged")])
def test_a_branch_only_tree_without_a_closed_pr_record_is_kept(
        tmp_path, name, hours, gh, why):
    st, sm, d, _ = made(tmp_path, name=name, gh=gh, hours_old=hours)  # ancestor of main
    out = run(st, sm)
    assert d.exists() and not out["reaped"]
    assert any(why in s for s in out["skipped"])
    assert not sm.git.worktree_calls("remove")


def test_a_branch_only_tree_with_a_gh_error_is_kept(tmp_path):
    class Boom(FakeGh):
        def __call__(self, repo, *args):
            return -1, ""
    st, sm, d, _ = made(tmp_path, name="Repo--x-review", gh=Boom())
    out = run(st, sm)
    assert d.exists() and not out["reaped"]


def test_a_branch_only_tree_with_a_closed_pr_record_is_reaped(tmp_path):
    st, sm, d, _ = made(tmp_path, name="Repo--x-review", gh=FakeGh(listed="CLOSED"))
    out = run(st, sm)
    assert not d.exists() and out["reaped"]
    pr_list = [c for c in sm.gh.calls if c[1:3] == ("pr", "list")]
    assert pr_list and "x" in pr_list[0]       # looked up by the remote branch name
