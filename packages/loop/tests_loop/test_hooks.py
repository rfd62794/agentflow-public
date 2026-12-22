"""The golden-path pre-push hook: real pushes to a bare remote through the installed hook.
And the live-checkout guard: real checkouts through the installed reference-transaction hook."""

import os
import subprocess
import time

import pytest

from agentflow_loop import hooks
from agentflow_loop.config import REPO_ROOT


def git(cwd, *args, check=True, env=None):
    return subprocess.run(["git", *args], cwd=cwd, check=check, capture_output=True, text=True,
                          env=env)


@pytest.fixture
def repo(tmp_path):
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    work = tmp_path / "work"
    git(tmp_path, "clone", "-q", str(origin), str(work))
    git(work, "config", "user.email", "t@example.invalid")
    git(work, "config", "user.name", "t")
    git(work, "checkout", "-q", "-b", "main")
    (work / "app.py").write_text("x = 1\n")
    hooks.install(work, check="echo CHECK-RAN; exit 1", root=REPO_ROOT)
    git(work, "add", ".")                                  # the hook is committed with the repo
    git(work, "commit", "-q", "-m", "base")
    git(work, "push", "-q", "--no-verify", "-u", "origin", "main")
    return work


def change(work, path, text="changed\n"):
    target = work / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", f"edit {path}")


def push(work, *extra):
    """(exit code, everything the push and its hook printed)."""
    out = git(work, "push", "-q", "origin", *extra, check=False)
    return out.returncode, out.stdout + out.stderr


def test_a_docs_only_push_skips_the_check(repo):
    change(repo, "docs/directives/X_Directive.md")
    change(repo, "README.md")
    change(repo, "docs/notes/with space.md")
    code, out = push(repo, "main")
    assert code == 0, out
    assert "docs-only push (3 files)" in out and "CHECK-RAN" not in out


def test_any_code_path_runs_the_check_and_a_failing_check_blocks_the_push(repo):
    change(repo, "docs/ok.md")
    change(repo, "app.py", "x = 2\n")
    code, out = push(repo, "main")
    assert code != 0 and "CHECK-RAN" in out
    git(repo, "reset", "-q", "--hard", "origin/main")
    change(repo, "pkg/notes.md")                          # a nested .md outside docs/ is code
    assert "CHECK-RAN" in push(repo, "main")[1]


def test_a_new_branch_is_judged_by_what_it_adds_and_patterns_are_configurable(repo):
    git(repo, "checkout", "-q", "-b", "claude/notes",
        env={**os.environ, "AGENTFLOW_ALLOW_LIVE_BRANCH": "1"})   # the guard's override
    change(repo, "docs/a.md")
    assert push(repo, "-u", "claude/notes")[0] == 0
    git(repo, "config", "agentflow.docsOnly", "docs/ *.md CHANGELOG")
    change(repo, "CHANGELOG")
    assert push(repo, "claude/notes")[0] == 0
    git(repo, "config", "agentflow.docsOnly", "CHANGELOG")
    change(repo, "docs/b.md")                              # docs/ no longer listed
    assert "CHECK-RAN" in push(repo, "claude/notes")[1]


def test_a_selector_runs_only_the_affected_tests_and_widens_on_doubt(repo):
    git(repo, "config", "agentflow.affectedCheck", "echo AFFECTED-RAN")
    git(repo, "config", "agentflow.selector",
        'cat "$AGENTFLOW_CHANGED_FILES" >&2; printf "t/test_a.py\\nt/test_b.py\\n"')
    change(repo, "app.py", "x = 2\n")
    code, out = push(repo, "main")
    assert code == 0 and "AFFECTED-RAN t/test_a.py t/test_b.py" in out
    assert "app.py" in out and "CHECK-RAN" not in out              # the list it was handed
    for rc, ran in (("10", "CHECK-RAN"), ("3", "CHECK-RAN")):      # full / unknown = full
        git(repo, "config", "agentflow.selector", f"exit {rc}")
        change(repo, "app.py", f"x = {rc}\n")
        assert ran in push(repo, "main")[1]
        git(repo, "reset", "-q", "--hard", "origin/main")
    git(repo, "config", "agentflow.selector", "exit 20")           # nothing to run
    change(repo, "app.py", "x = 20\n")
    code, out = push(repo, "main")
    assert code == 0 and "nothing to run" in out and "CHECK-RAN" not in out
    git(repo, "config", "--unset", "agentflow.affectedCheck")      # half-configured: full
    change(repo, "app.py", "x = 21\n")
    assert "CHECK-RAN" in push(repo, "main")[1]


def test_install_never_clobbers_a_custom_hook_and_show_says_what_is_there(repo):
    hook = repo / ".githooks" / "pre-push"
    hook.write_text("#!/bin/sh\nexit 0\n")
    with pytest.raises(hooks.HookError, match="differs"):
        hooks.install(repo, root=REPO_ROOT)
    assert "custom hook" in hooks.show(repo, root=REPO_ROOT)[0]
    done = hooks.install(repo, force=True, root=REPO_ROOT)
    assert any("pre-push.bak" in line for line in done)
    assert (repo / ".githooks" / "pre-push.bak").read_text() == "#!/bin/sh\nexit 0\n"
    shown = hooks.show(repo, root=REPO_ROOT)
    assert "golden-path template" in shown[0]
    assert "agentflow.check: echo CHECK-RAN; exit 1" in shown
    with pytest.raises(hooks.HookError, match="not a git checkout"):
        hooks.install(repo.parent / "nowhere", root=REPO_ROOT)


def test_install_writes_the_guard_next_to_pre_push_and_show_reports_it(repo):
    guard = repo / ".githooks" / "reference-transaction"
    assert guard.read_bytes() == hooks.guard_template(REPO_ROOT).read_bytes()
    shown = hooks.show(repo, root=REPO_ROOT)
    assert any(line.startswith("guard:") and "live-checkout guard template" in line
               for line in shown)


# --- the live-checkout guard (reference-transaction): real git, real refusals ---
# Mirrors the observed-results table in the Live Checkout Guard directive: run
# through git itself, never by invoking sh directly.


@pytest.fixture
def live(tmp_path):
    """A primary checkout on main with only the guard installed via hooks.guard,
    committed with the repo like a real install."""
    work = tmp_path / "live"
    git(tmp_path, "init", "-q", "-b", "main", str(work))
    git(work, "config", "user.email", "t@example.invalid")
    git(work, "config", "user.name", "t")
    (work / "app.py").write_text("x = 1\n")
    git(work, "add", ".")
    git(work, "commit", "-q", "-m", "base")
    hooks.guard(work, root=REPO_ROOT)
    git(work, "add", ".")
    git(work, "commit", "-q", "-m", "the guard")
    return work


def branch(work):
    return git(work, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()


def move_head(work, target, *, create=False):
    """Move the live checkout's HEAD to branch `target` (creating it first when
    `create`, like `checkout -b`), through the installed guard. Git 2.46+ hands a
    HEAD symref move to reference-transaction itself, so this is the real
    `git checkout`. An older git never shows the hook that move (the guard then
    reports itself inert - test_an_old_git_is_reported_as_an_inert_guard), so the
    seam is the transaction git 2.46+ would send - `<old> ref:refs/heads/<target>
    HEAD` - delivered through git's own hook runner (`git hook run`, same
    core.hooksPath, same repo environment). Either way the installed hook decides;
    the branch creation itself is a real ref transaction through the hook on every git.
    Returns the CompletedProcess of the HEAD move."""
    if not hooks.guard_inert_reason():
        return git(work, "checkout", *(["-b"] if create else []), target, check=False)
    if create:
        git(work, "branch", target)
    old = "ref:" + git(work, "symbolic-ref", "HEAD").stdout.strip()
    payload = work.parent / f"rt-{target}.stdin"
    payload.write_text(f"{old} ref:refs/heads/{target} HEAD\n")
    out = git(work, "hook", "run", f"--to-stdin={payload}", "reference-transaction",
              "--", "prepared", check=False)
    if out.returncode == 0:                    # the guard let it through: do the move
        git(work, "symbolic-ref", "HEAD", f"refs/heads/{target}")
    return out


def initializing_lock(work, name="agentflow-verify-dead", age_seconds=0):
    """A worktree admin `locked` file in the state a killed `worktree add`
    leaves behind; `age_seconds` backdates its mtime."""
    lock = work / ".git" / "worktrees" / name / "locked"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("initializing\n")
    if age_seconds:
        stamp = time.time() - age_seconds
        os.utime(lock, (stamp, stamp))
    return lock


def test_a_fresh_initializing_lock_passes_but_a_stale_one_is_wreckage(live):
    lock = initializing_lock(live)
    out = move_head(live, "fresh-lock-pass", create=True)
    assert out.returncode == 0, out.stderr
    assert branch(live) == "fresh-lock-pass"
    assert move_head(live, "main").returncode == 0
    stamp = time.time() - 601
    os.utime(lock, (stamp, stamp))
    out = move_head(live, "stale-lock-refused", create=True)
    assert out.returncode != 0
    assert "live checkout stays on main" in out.stderr
    assert branch(live) == "main"


def test_checkout_b_in_the_live_checkout_is_refused_and_stays_on_main(live):
    out = move_head(live, "feat", create=True)
    assert out.returncode != 0
    assert "live checkout stays on main" in out.stderr
    assert "git worktree add" in out.stderr
    assert branch(live) == "main"
    # `checkout -b` creates the branch ref in an earlier transaction; only the
    # HEAD move is refused, so `feat` now exists - and switching to it is
    # refused just the same.
    assert git(live, "rev-parse", "--verify", "feat").returncode == 0
    out = move_head(live, "feat")                          # an existing branch is refused too
    assert out.returncode != 0 and branch(live) == "main"
    assert move_head(live, "main").returncode == 0         # back to main is always allowed


def test_an_old_git_is_reported_as_an_inert_guard(live, monkeypatch):
    """Below git 2.46 the guard is installed but blind to branch switches; install,
    guard and show must say so rather than imply protection. From 2.46 on (and when
    the version is unreadable) they add nothing. The version is a seam, so both
    sides run on every machine whatever git it has."""
    assert hooks.guard_inert_reason((2, 43)).startswith("warning: git 2.43 ")
    assert hooks.guard_inert_reason((2, 46)) == ""
    assert hooks.guard_inert_reason((3, 0)) == ""
    monkeypatch.setattr(hooks, "_git_version", lambda: (2, 43))
    for lines in (hooks.guard(live, root=REPO_ROOT), hooks.show(live, root=REPO_ROOT)):
        assert any("cannot refuse a checkout" in line for line in lines)
    monkeypatch.setattr(hooks, "_git_version", lambda: (2, 47))
    for lines in (hooks.guard(live, root=REPO_ROOT), hooks.show(live, root=REPO_ROOT)):
        assert not any("cannot refuse" in line for line in lines)
    monkeypatch.setattr(hooks, "_git_version", lambda: None)
    assert hooks.guard_inert_reason() == ""


def test_worktree_add_is_allowed_and_the_worktree_can_move_branches(live, tmp_path):
    wt = tmp_path / "wt"
    git(live, "worktree", "add", str(wt), "-b", "wtb")
    assert branch(wt) == "wtb"
    git(wt, "checkout", "-b", "wtc")                       # a worktree lives off main on purpose
    assert branch(wt) == "wtc"
    assert branch(live) == "main"


def test_the_override_a_rebase_and_a_detached_head_pass_the_guard(live):
    env = dict(os.environ, AGENTFLOW_ALLOW_LIVE_BRANCH="1")
    assert git(live, "checkout", "-b", "feat", check=False, env=env).returncode == 0
    assert branch(live) == "feat"
    change(live, "b.py")
    out = git(live, "rebase", "main", check=False)          # sha moves, never ref:
    assert out.returncode == 0, out.stderr
    assert branch(live) == "feat"
    git(live, "checkout", "main")                            # back to main is always allowed
    git(live, "checkout", "--detach")
    assert branch(live) == "HEAD"


def test_guard_never_clobbers_a_custom_hook_and_show_reports_it(live):
    hook = live / ".githooks" / "reference-transaction"
    hook.write_text("#!/bin/sh\nexit 0\n")
    with pytest.raises(hooks.HookError, match="differs"):
        hooks.guard(live, root=REPO_ROOT)
    shown = hooks.show(live, root=REPO_ROOT)
    assert any(line.startswith("guard:") and "custom hook" in line for line in shown)
    done = hooks.guard(live, force=True, root=REPO_ROOT)
    assert any("reference-transaction.bak" in line for line in done)
    assert (live / ".githooks" / "reference-transaction.bak").read_text() == "#!/bin/sh\nexit 0\n"
    assert git(live, "config", "--get", "core.hooksPath").stdout.strip() == ".githooks"
