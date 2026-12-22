"""push_status's fetch -> integrate -> push cycle (2026-09-27 non-fast-forward fix).

Every scenario here is two independent checkouts of the same bare `origin` -
the shape the laptop, the Tower and cleanroom actually have - racing to push
a queue status commit. Before the fix, push_status only ever ran a bare
`git push`, so the loser of the race got "non-fast-forward" and stayed
pending forever (nothing ever fetched or integrated on a retry either).
"""

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from directive_queue_mcp import queue_block as qb
from directive_queue_mcp import store
from tests_queue.conftest import run_git
from tests_queue.test_commit_status import configure
from tests_queue.test_store import NOW, write_directive


def _clone_origin(repo, tmp_path, name):
    url = run_git(repo, "remote", "get-url", "origin").strip()
    dest = tmp_path / name
    run_git(tmp_path, "clone", "-q", url, str(dest))
    # git does not track empty directories, and the `repo` fixture's own
    # docs/directives/ has never held a committed file, so a fresh clone
    # does not have it on disk yet - write_directive assumes it does.
    (dest / "docs" / "directives").mkdir(parents=True, exist_ok=True)
    return dest


def _origin_tip(repo):
    run_git(repo, "fetch", "-q", "origin")
    return run_git(repo, "rev-parse", "origin/main").strip()


def test_two_peers_writing_different_directives_both_end_up_pushed_and_ff(repo, tmp_path, monkeypatch):
    # A state_dir defers the push past the write (store.PUSH_AT_ONCE) - without
    # one, "Queued" pushes immediately inside update_status itself, and there
    # would be nothing left for the explicit push_status calls below to race.
    sd = tmp_path / "state"
    configure(monkeypatch, tmp_path, f'[install]\nstate_dir = "{sd.as_posix()}"\n'
                                     "[queue]\ncommit_status = true\n")
    peer = _clone_origin(repo, tmp_path, "peer")

    path_a = write_directive(repo, "# A\n\nBody.\n", name="A_Directive.md")
    store.update_status(path_a, repo, "Queued", None, "robert-claude", now=NOW)

    path_b = write_directive(peer, "# B\n\nBody.\n", name="B_Directive.md")
    store.update_status(path_b, peer, "Queued", None, "robert-claude", now=NOW)

    # peer wins the race and publishes first - repo's checkout is now behind
    # origin AND carries its own unpushed commit, the exact non-fast-forward
    # shape the bug reproduces. clear_pending mirrors what commit_status does
    # on a successful push - both repos start out pending (neither status
    # write is "In progress"/"Done", so PUSH_AT_ONCE didn't push them itself).
    assert store.push_status(peer) is True
    store.clear_pending(peer)
    assert store.push_status(repo) is True
    store.clear_pending(repo)

    tip_from_repo = _origin_tip(repo)
    tip_from_peer = _origin_tip(peer)
    assert tip_from_repo == tip_from_peer                 # one linear history, not two heads
    assert run_git(repo, "rev-parse", "HEAD").strip() == tip_from_repo   # repo fast-forwarded onto it

    tree = run_git(repo, "ls-tree", "-r", "--name-only", "origin/main")
    assert "docs/directives/A_Directive.md" in tree
    assert "docs/directives/B_Directive.md" in tree
    assert store.pending_repos() == []


def _diverged_canonical(repo, tmp_path, monkeypatch):
    """The Tower shape as a fixture (2026-12-03 12:00): canonical `upstream`
    plus an `origin` mirror carrying a commit canonical lacks; canonical has
    moved on too, and `repo` holds its own unpushed queue write."""
    sd = tmp_path / "state"
    configure(monkeypatch, tmp_path, f'[install]\nstate_dir = "{sd.as_posix()}"\n'
                                     "[queue]\ncommit_status = true\n")
    upstream = tmp_path / "upstream.git"
    run_git(tmp_path, "init", "-q", "--bare", "-b", "main", str(upstream))
    run_git(repo, "remote", "add", "upstream", str(upstream))
    run_git(repo, "push", "-q", "upstream", "main")
    run_git(repo, "fetch", "-q", "upstream")
    monkeypatch.setattr(store.config, "canonical_remote_name",
                        lambda root, name, env=None: "upstream")
    mirror = _clone_origin(repo, tmp_path, "mirrorwork")
    (mirror / "mirror_only.txt").write_text("org-only\n", encoding="utf-8")
    run_git(mirror, "add", "mirror_only.txt")
    run_git(mirror, "commit", "-q", "-m", "mirror-only work")
    run_git(mirror, "push", "-q", "origin", "main")
    canon = tmp_path / "canonwork"
    run_git(tmp_path, "clone", "-q", str(upstream), str(canon))
    (canon / "canonical.txt").write_text("v2\n", encoding="utf-8")
    run_git(canon, "add", "canonical.txt")
    run_git(canon, "commit", "-q", "-m", "canonical work")
    run_git(canon, "push", "-q", "origin", "main")
    path = write_directive(repo, "# A\n\nBody.\n", name="A_Directive.md")
    store.update_status(path, repo, "Queued", None, "robert-claude", now=NOW)
    return upstream, canon


def test_only_the_canonical_remote_is_integrated_never_the_mirror(repo, tmp_path, monkeypatch):
    upstream, _ = _diverged_canonical(repo, tmp_path, monkeypatch)
    origin = tmp_path / "origin.git"
    mirror_tip = run_git(origin, "rev-parse", "main").strip()

    assert store.push_status(repo) is False      # the diverged mirror rejects the ff push
    head = run_git(repo, "rev-parse", "HEAD").strip()
    assert run_git(upstream, "rev-parse", "main").strip() == head   # canonical took it
    assert (repo / "canonical.txt").exists()                        # rebased onto canonical
    assert not (repo / "mirror_only.txt").exists()                  # mirror never merged in
    assert "Merge " not in run_git(repo, "log", "--format=%s", "-5")
    assert run_git(repo, "rev-list", "--merges", "--count", "HEAD").strip() == "0"
    assert run_git(origin, "rev-parse", "main").strip() == mirror_tip   # mirror untouched
    _assert_clean_no_rebase_or_merge(repo)


def test_a_rewound_canonical_is_neither_integrated_nor_pushed(repo, tmp_path, monkeypatch, capsys):
    """Canonical main moved somewhere that does not descend from the tracking
    ref this checkout last saw (a force-push, a wrong remote): refuse."""
    upstream, canon = _diverged_canonical(repo, tmp_path, monkeypatch)
    run_git(repo, "fetch", "-q", "upstream")                 # last-known = canonical work
    run_git(canon, "reset", "-q", "--hard", "HEAD~1")
    (canon / "rewritten.txt").write_text("x\n", encoding="utf-8")
    run_git(canon, "add", "rewritten.txt")
    run_git(canon, "commit", "-q", "-m", "rewritten history")
    run_git(canon, "push", "-q", "--force", "origin", "main")
    rewritten = run_git(upstream, "rev-parse", "main").strip()
    before = run_git(repo, "rev-parse", "HEAD").strip()

    assert store.push_status(repo) is False
    assert "does not descend from the last-known head" in capsys.readouterr().err
    assert run_git(repo, "rev-parse", "HEAD").strip() == before     # nothing integrated
    assert run_git(upstream, "rev-parse", "main").strip() == rewritten   # nothing pushed
    _assert_clean_no_rebase_or_merge(repo)


def test_integration_remote_resolution(repo, monkeypatch):
    monkeypatch.setattr(store.config, "canonical_remote_name",
                        lambda root, name, env=None: "upstream")
    assert store._integration_remote(repo, ["origin", "upstream"]) == "upstream"
    monkeypatch.setattr(store.config, "canonical_remote_name",
                        lambda root, name, env=None: None)
    # no remote names the canonical account (a team repo): legacy choice
    assert store._integration_remote(repo, ["fork"]) == "fork"
    assert store._integration_remote(repo, ["fork", "origin"]) == "origin"
    assert store._integration_remote(repo, ["a", "b"]) is None


def test_store_git_never_opens_an_editor(repo, monkeypatch):
    """2026-09-28: `rebase --continue` ran `git commit -e` and blocked forever on
    an editor under pythonw, wedging the live checkout. The store's git calls
    must override any configured editor with a non-interactive one."""
    monkeypatch.setenv("GIT_EDITOR", "false")        # an editor that would fail/block
    monkeypatch.setenv("GIT_SEQUENCE_EDITOR", "false")
    monkeypatch.setenv("EDITOR", "false")
    run_git(repo, "config", "core.editor", "false")
    out = store.git(repo, "var", "GIT_EDITOR")
    assert out.returncode == 0 and out.stdout.strip() == "true"


def test_same_directive_race_resolves_to_a_union_log(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_EDITOR", "false")        # prove the union path needs no editor
    sd = tmp_path / "state"
    configure(monkeypatch, tmp_path, f'[install]\nstate_dir = "{sd.as_posix()}"\n'
                                     "[queue]\ncommit_status = true\n")

    # Both writers start from the identical blockless file - neither has seen
    # the other's write yet, which is exactly how the race happens: both pass
    # their own optimistic expected-status check against the same old state.
    path = write_directive(repo, "# Shared\n\nBody.\n", name="Shared_Directive.md")
    run_git(repo, "add", "docs/directives/Shared_Directive.md")
    run_git(repo, "commit", "-q", "-m", "add shared directive")
    run_git(repo, "push", "-q", "origin", "main")
    peer = _clone_origin(repo, tmp_path, "peer")
    peer_path = peer / "docs" / "directives" / "Shared_Directive.md"

    now_a = "2026-09-19 14:00"
    now_b = "2026-09-19 14:05"
    store.update_status(path, repo, "Queued", None, "robert-claude", now=now_a)
    store.update_status(peer_path, peer, "Queued", None, "robert-claude", now=now_b)

    assert store.push_status(peer) is True   # peer wins the race and publishes first
    store.clear_pending(peer)
    assert store.push_status(repo) is True   # repo's push must integrate around the conflict
    store.clear_pending(repo)

    origin_text = run_git(repo, "show", f"{_origin_tip(repo)}:docs/directives/Shared_Directive.md")
    state = qb.parse(origin_text)
    assert state is not None
    assert state.status == "Queued"          # both sides wrote the same status - no ambiguity
    assert len(state.log) == 2                # neither entry was dropped
    assert any(now_a in entry for entry in state.log)
    assert any(now_b in entry for entry in state.log)
    assert store.pending_repos() == []


def test_a_wedged_status_side_refuses_the_union_resolution(repo, tmp_path, monkeypatch):
    """_resolve_queue_conflicts' union ends in qb.splice -> render: when the
    winning side's `| Status |` cell is an annotation no STATUSES member
    (the 2026-10-14 wedge), render refuses, the resolution reports not-clean,
    and the checkout comes back un-rebased/un-merged for a human to normalize
    the cell - the wedge is never written back by a resolver."""
    sd = tmp_path / "state"
    configure(monkeypatch, tmp_path, f'[install]\nstate_dir = "{sd.as_posix()}"\n'
                                     "[queue]\ncommit_status = true\n")

    path = write_directive(repo, "# Shared\n\nBody.\n", name="Shared_Directive.md")
    run_git(repo, "add", "docs/directives/Shared_Directive.md")
    run_git(repo, "commit", "-q", "-m", "add shared directive")
    run_git(repo, "push", "-q", "origin", "main")
    peer = _clone_origin(repo, tmp_path, "peer")
    peer_path = peer / "docs" / "directives" / "Shared_Directive.md"

    store.update_status(peer_path, peer, "Queued", None, "robert-claude",
                        now="2026-10-14 09:00")
    # repo's side carries a hand-written wedge with the LATER log stamp - the
    # union would take its Status cell, and that cell is what must refuse.
    path.write_text(
        "# Shared\n\nBody.\n\n<!-- queue:start -->\n## Queue\n\n"
        "| Field | Value |\n|---|---|\n"
        "| Status | Review (fix round 1: B1 idle guard) |\n\n"
        "**Status log**\n"
        "- 2026-10-14 10:00 · devin · none → Review (fix round 1: B1 idle guard)\n"
        "<!-- queue:end -->\n", encoding="utf-8")
    run_git(repo, "add", "docs/directives/Shared_Directive.md")
    run_git(repo, "commit", "-q", "-m", "hand-wedged status cell")

    assert store.push_status(peer) is True   # peer publishes first
    store.clear_pending(peer)

    local_head_before = run_git(repo, "rev-parse", "HEAD").strip()
    assert store.push_status(repo) is False  # the union cannot write the wedge
    _assert_clean_no_rebase_or_merge(repo)
    # Nothing lost: the wedged commit is still local and unpushed, verbatim.
    assert run_git(repo, "rev-parse", "HEAD").strip() == local_head_before
    assert qb.parse(path.read_text(encoding="utf-8")).status == \
        "Review (fix round 1: B1 idle guard)"


def test_dirty_non_queue_tree_leaves_the_repo_pending(repo, tmp_path, monkeypatch):
    sd = tmp_path / "state"
    configure(monkeypatch, tmp_path, f'[install]\nstate_dir = "{sd.as_posix()}"\n'
                                     "[queue]\ncommit_status = true\n")
    peer = _clone_origin(repo, tmp_path, "peer")

    path_b = write_directive(peer, "# B\n\nBody.\n", name="B_Directive.md")
    store.update_status(path_b, peer, "Queued", None, "robert-claude", now=NOW)
    # peer publishes first (via the same flow the flow beat uses, so its own
    # pending mark clears too) - repo is now behind origin.
    assert store.flush_pending() == {"pushed": [str(peer.resolve())], "pending": [],
                                     "dropped": 0}

    path_a = write_directive(repo, "# A\n\nBody.\n", name="A_Directive.md")
    store.update_status(path_a, repo, "Queued", None, "robert-claude", now=NOW)
    assert store.pending_repos() == [str(repo.resolve())]

    # A tracked, non-queue file left dirty - integration must not touch it,
    # and the write must stay pending rather than integrate over it.
    (repo / "README.md").write_text("dirty edit\n", encoding="utf-8")
    run_git(repo, "fetch", "-q", "origin")   # the last-known tip now shows behind

    # Ahead of origin AND behind it with a dirty tree - the diverged wedge the
    # flush's pre-flight defers by name rather than fighting every pass.
    flushed = store.flush_pending()
    assert flushed == {"pushed": [], "pending": [str(repo.resolve())], "dropped": 0,
                       "deferred": [{"repo": str(repo.resolve()),
                                     "reason": "push deferred: diverged",
                                     "state": "diverged"}]}
    assert (repo / "README.md").read_text(encoding="utf-8") == "dirty edit\n"
    # repo's own commit for A is still there, local and unpushed - nothing was
    # rebased, merged, or dropped while the tree was refused.
    assert run_git(repo, "log", "-1", "--format=%s").strip().startswith("Queue:")


def _git_dir(repo: Path) -> Path:
    return Path(run_git(repo, "rev-parse", "--absolute-git-dir").strip())


def _assert_clean_no_rebase_or_merge(repo: Path) -> None:
    git_dir = _git_dir(repo)
    assert not (git_dir / "rebase-merge").exists()
    assert not (git_dir / "rebase-apply").exists()
    assert not (git_dir / "MERGE_HEAD").exists()
    assert run_git(repo, "status", "--porcelain").strip() == ""


def test_non_queue_conflict_aborts_and_leaves_a_clean_tree(repo, tmp_path, monkeypatch):
    """A conflict OUTSIDE the queue block (two writers editing the directive's
    own prose, not just the machine-managed block) is not _resolve_queue_
    conflicts' job - it must refuse to guess, and both _rebase_onto and
    _merge_fallback must abort cleanly rather than leave the checkout mid
    -rebase or mid-merge."""
    sd = tmp_path / "state"
    configure(monkeypatch, tmp_path, f'[install]\nstate_dir = "{sd.as_posix()}"\n'
                                     "[queue]\ncommit_status = true\n")

    path = write_directive(repo, "# Shared\n\nOriginal body.\n", name="Shared_Directive.md")
    run_git(repo, "add", "docs/directives/Shared_Directive.md")
    run_git(repo, "commit", "-q", "-m", "add shared directive")
    run_git(repo, "push", "-q", "origin", "main")
    peer = _clone_origin(repo, tmp_path, "peer")
    peer_path = peer / "docs" / "directives" / "Shared_Directive.md"

    # Each side edits the SAME body line differently before its own status
    # write - a real prose conflict, not the queue-block-only shape the union
    # resolver knows how to merge.
    path.write_text("# Shared\n\nRepo's version of the body.\n", encoding="utf-8")
    peer_path.write_text("# Shared\n\nPeer's version of the body.\n", encoding="utf-8")
    store.update_status(path, repo, "Queued", None, "robert-claude", now=NOW)
    store.update_status(peer_path, peer, "Queued", None, "robert-claude", now=NOW)

    assert store.push_status(peer) is True   # peer wins the race and publishes first
    store.clear_pending(peer)

    local_head_before = run_git(repo, "rev-parse", "HEAD").strip()
    assert store.push_status(repo) is False  # cannot be resolved as a queue-block union
    assert store.pending_repos() == [str(repo.resolve())]

    _assert_clean_no_rebase_or_merge(repo)
    # Nothing lost: repo's own commit is still sitting local and unpushed,
    # exactly where it was before the failed integration attempt.
    assert run_git(repo, "rev-parse", "HEAD").strip() == local_head_before


def test_push_race_exhausts_retries_and_gives_up(repo, tmp_path, monkeypatch):
    """A remote that keeps rejecting the push (a peer that never stops racing,
    or a genuinely stuck remote) must not retry forever - PUSH_RACE_RETRIES
    bounds it, and the repo rejoins the pending list for the next beat."""
    sd = tmp_path / "state"
    configure(monkeypatch, tmp_path, f'[install]\nstate_dir = "{sd.as_posix()}"\n'
                                     "[queue]\ncommit_status = true\n")
    path = write_directive(repo, "# A\n\nBody.\n", name="A_Directive.md")
    store.update_status(path, repo, "Queued", None, "robert-claude", now=NOW)

    real_git = store.git
    push_attempts = []

    def flaky_git(repo_root, *args, timeout=None):
        if args[:1] == ("push",):
            push_attempts.append(args)
            return subprocess.CompletedProcess(
                args, 1, stdout="",
                stderr="! [rejected] HEAD -> main (non-fast-forward)\n")
        return real_git(repo_root, *args, timeout=timeout)

    monkeypatch.setattr(store, "git", flaky_git)

    assert store.push_status(repo) is False
    assert len(push_attempts) == store.PUSH_RACE_RETRIES + 1
    assert store.pending_repos() == [str(repo.resolve())]
    _assert_clean_no_rebase_or_merge(repo)


def test_exception_mid_rebase_leaves_no_rebase_state(repo, tmp_path, monkeypatch):
    """git() (or anything _rebase_onto calls) raising instead of returning a
    nonzero code must not leave the checkout mid-rebase - the try/finally
    aborts whatever rebase-merge/rebase-apply state git left behind, exactly
    as a normal conflict failure does."""
    sd = tmp_path / "state"
    configure(monkeypatch, tmp_path, f'[install]\nstate_dir = "{sd.as_posix()}"\n'
                                     "[queue]\ncommit_status = true\n")
    path = write_directive(repo, "# Shared\n\nBody.\n", name="Shared_Directive.md")
    run_git(repo, "add", "docs/directives/Shared_Directive.md")
    run_git(repo, "commit", "-q", "-m", "add shared directive")
    run_git(repo, "push", "-q", "origin", "main")
    peer = _clone_origin(repo, tmp_path, "peer")
    peer_path = peer / "docs" / "directives" / "Shared_Directive.md"

    now_a = "2026-09-19 14:00"
    now_b = "2026-09-19 14:05"
    store.update_status(path, repo, "Queued", None, "robert-claude", now=now_a)
    store.update_status(peer_path, peer, "Queued", None, "robert-claude", now=now_b)
    run_git(peer, "push", "-q", "origin", "main")   # peer wins the race
    run_git(repo, "fetch", "-q", "origin")

    real_git = store.git

    def exploding_git(repo_root, *args, timeout=None):
        if args[:2] == ("rebase", "--continue"):
            raise RuntimeError("simulated crash mid-rebase")
        return real_git(repo_root, *args, timeout=timeout)

    monkeypatch.setattr(store, "git", exploding_git)
    local_head_before = run_git(repo, "rev-parse", "HEAD").strip()

    with pytest.raises(RuntimeError, match="simulated crash mid-rebase"):
        store._rebase_onto(repo, "origin/main")

    _assert_clean_no_rebase_or_merge(repo)
    assert run_git(repo, "rev-parse", "HEAD").strip() == local_head_before


def test_exception_mid_merge_leaves_no_merge_state(repo, tmp_path, monkeypatch):
    """Same guarantee as the rebase case, for _merge_fallback's own commit
    --no-edit step."""
    sd = tmp_path / "state"
    configure(monkeypatch, tmp_path, f'[install]\nstate_dir = "{sd.as_posix()}"\n'
                                     "[queue]\ncommit_status = true\n")
    path = write_directive(repo, "# Shared\n\nBody.\n", name="Shared_Directive.md")
    run_git(repo, "add", "docs/directives/Shared_Directive.md")
    run_git(repo, "commit", "-q", "-m", "add shared directive")
    run_git(repo, "push", "-q", "origin", "main")
    peer = _clone_origin(repo, tmp_path, "peer")
    peer_path = peer / "docs" / "directives" / "Shared_Directive.md"

    now_a = "2026-09-19 14:00"
    now_b = "2026-09-19 14:05"
    store.update_status(path, repo, "Queued", None, "robert-claude", now=now_a)
    store.update_status(peer_path, peer, "Queued", None, "robert-claude", now=now_b)
    run_git(peer, "push", "-q", "origin", "main")   # peer wins the race
    run_git(repo, "fetch", "-q", "origin")

    real_git = store.git

    def exploding_git(repo_root, *args, timeout=None):
        if args[:2] == ("commit", "--no-edit"):
            raise RuntimeError("simulated crash mid-merge")
        return real_git(repo_root, *args, timeout=timeout)

    monkeypatch.setattr(store, "git", exploding_git)
    local_head_before = run_git(repo, "rev-parse", "HEAD").strip()

    with pytest.raises(RuntimeError, match="simulated crash mid-merge"):
        store._merge_fallback(repo, "origin/main")

    _assert_clean_no_rebase_or_merge(repo)
    assert run_git(repo, "rev-parse", "HEAD").strip() == local_head_before


_LOCK_WORKER = """
import sys, time
from pathlib import Path
from directive_queue_mcp import store

repo_root, log_path, label, hold_seconds = sys.argv[1:5]
with store.QueueLock(Path(repo_root), timeout=20):
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(label + " start\\n")
    time.sleep(float(hold_seconds))
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(label + " end\\n")
"""


def test_two_processes_contend_for_the_lock_and_serialize(repo, tmp_path):
    """Two real OS processes racing for the same checkout's QueueLock must
    never hold it at once - one's start/end pair must be complete before the
    other's start is recorded."""
    log_path = tmp_path / "lock_log.txt"
    log_path.write_text("", encoding="utf-8")
    p1 = subprocess.Popen([sys.executable, "-c", _LOCK_WORKER, str(repo), str(log_path), "A", "0.4"])
    p2 = subprocess.Popen([sys.executable, "-c", _LOCK_WORKER, str(repo), str(log_path), "B", "0.4"])
    assert p1.wait(timeout=30) == 0
    assert p2.wait(timeout=30) == 0

    lines = [line.strip() for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 4
    first_label = lines[0].split()[0]
    other_label = "B" if first_label == "A" else "A"
    # Whichever process got the lock first must fully finish (start AND end)
    # before the other's start is ever recorded - proof the two never
    # overlapped inside the lock.
    assert lines[:2] == [f"{first_label} start", f"{first_label} end"]
    assert lines[2:4] == [f"{other_label} start", f"{other_label} end"]


def test_stale_pid_lock_is_taken_over(repo):
    """A lock file naming a pid that is no longer alive (the holder crashed or
    was killed without releasing) must not wedge every future writer forever
    - the next contender proves the pid is dead and takes the lock over."""
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    dead_pid = dead.pid

    lock = store.QueueLock(repo, timeout=5)
    lock._path.parent.mkdir(parents=True, exist_ok=True)
    lock._path.write_text(str(dead_pid), encoding="ascii")

    lock.acquire()   # must take the stale lock over, not time out waiting on a dead pid
    try:
        assert lock._path.read_text(encoding="ascii").strip() == str(os.getpid())
    finally:
        lock.release()
    assert not lock._path.exists()


def test_queue_lock_name_selects_a_sibling_file_that_never_contends(repo):
    """`name=` gives another critical section (the entity-token registry, the
    verify lane) its own lock file beside agentflow-queue.lock: the two never
    block each other, and the default name is byte-identical to before."""
    queue_lock = store.QueueLock(repo, timeout=5)
    other = store.QueueLock(repo, timeout=5, name="agentflow-entities.lock")
    assert other._path.parent == queue_lock._path.parent
    assert other._path.name == "agentflow-entities.lock"
    assert queue_lock._path.name == store.LOCK_FILE_NAME
    with queue_lock:
        with other:                              # would time out if they shared a file
            assert queue_lock._path.exists() and other._path.exists()
    assert not other._path.exists() and not queue_lock._path.exists()


def test_try_acquire_is_one_attempt_against_a_live_holder(repo):
    """try_acquire never waits: True with the pid file written when free, False
    - the live holder's file untouched - while a live holder has it, and free
    again after release."""
    lock = store.QueueLock(repo, timeout=5)
    assert lock.try_acquire() is True
    try:
        assert lock._path.read_text(encoding="ascii").strip() == str(os.getpid())
        other = store.QueueLock(repo, timeout=5)
        assert other.try_acquire() is False
        assert not other._held                          # False, never a half-taken lock
        assert lock._path.read_text(encoding="ascii").strip() == str(os.getpid())
    finally:
        lock.release()
    assert not lock._path.exists()
    other = store.QueueLock(repo, timeout=5)
    assert other.try_acquire() is True                  # free again after release
    other.release()


def test_try_acquire_steals_a_dead_holder_once(repo):
    """A lock file naming a dead pid is taken over on the single attempt -
    the same stale-steal acquire() does, with no sleep in between."""
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    lock = store.QueueLock(repo, timeout=5)
    lock._path.parent.mkdir(parents=True, exist_ok=True)
    lock._path.write_text(str(dead.pid), encoding="ascii")
    assert lock.try_acquire() is True
    try:
        assert lock._path.read_text(encoding="ascii").strip() == str(os.getpid())
    finally:
        lock.release()
    assert not lock._path.exists()


def test_try_acquire_does_not_fight_a_mid_write_or_unreadable_file(repo, monkeypatch):
    """A lock file that cannot be proven stale (mid-write, unreadable) is
    treated exactly as a live holder: False, file left alone."""
    lock = store.QueueLock(repo, timeout=5)
    lock._path.parent.mkdir(parents=True, exist_ok=True)
    lock._path.write_text("still-being-written", encoding="ascii")
    assert lock.try_acquire() is False
    assert lock._path.read_text(encoding="ascii") == "still-being-written"


def test_lock_timeout_scales_with_remote_count(repo, monkeypatch):
    """The 180s LOCK_TIMEOUT was sized for ONE remote's fetch+push; a
    multi-remote install's push_status/commit_status does that work per remote
    under the same lock, so the wait scales - and clamps at LOCK_TIMEOUT_MAX."""
    for count, expected in ((1, store.LOCK_TIMEOUT), (3, 360.0), (20, store.LOCK_TIMEOUT_MAX)):
        monkeypatch.setattr(store.config, "remotes_to_check",
                            lambda repo_root, count=count: ["origin"] * count)
        assert store._lock_timeout(repo) == expected


def test_push_status_uses_the_scaled_lock_timeout(repo, monkeypatch):
    """push_status and commit_status must build their QueueLock with
    _lock_timeout(repo_root), not the bare LOCK_TIMEOUT default - the scaling
    only matters if the construction sites actually pass it."""
    monkeypatch.setattr(store.config, "remotes_to_check",
                        lambda repo_root: ["origin", "mirror", "backup"])
    seen = []
    real_init = store.QueueLock.__init__

    def spy(self, repo_root, timeout=store.LOCK_TIMEOUT, *, name=store.LOCK_FILE_NAME):
        seen.append(timeout)
        return real_init(self, repo_root, timeout, name=name)

    monkeypatch.setattr(store.QueueLock, "__init__", spy)
    monkeypatch.setattr(store, "_push_status_locked", lambda repo_root: True)
    store.push_status(repo)
    monkeypatch.setattr(store, "commit_file", lambda repo_root, path, message: None)
    store.commit_status(repo, repo / "docs" / "directives" / "A.md",
                        "Queued", "Review", "robert-claude")
    assert seen == [360.0, 360.0]


def test_a_hung_git_call_is_killed_with_its_children_and_frees_the_index(repo, monkeypatch, capsys):
    """A local git call that hangs - `rebase --continue`'s spawned `git commit
    -e` waiting on an editor, the 2026-09-28 wedge - is bounded by
    LOCAL_GIT_TIMEOUT, and the kill takes the whole tree: a plain proc.kill()
    would orphan the grandchild still holding .git/index.lock."""
    monkeypatch.setattr(store, "_NONINTERACTIVE",
                        {**store._NONINTERACTIVE,
                         "GIT_EDITOR": f'"{sys.executable}" -c "import time; time.sleep(60)"'})
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        store.git(repo, "commit", "--allow-empty", "-e", "-m", "x", timeout=2)
    assert time.monotonic() - started < 20
    assert "hung past 2s" in capsys.readouterr().err
    assert not (repo / ".git" / "index.lock").exists()
    run_git(repo, "status", "--porcelain")


def test_a_rebase_continue_timeout_leaves_no_rebase_state(repo, tmp_path, monkeypatch):
    """The same shape as test_exception_mid_rebase_leaves_no_rebase_state, but
    the wrapped git raises TimeoutExpired - the exception a LOCAL_GIT_TIMEOUT
    hang now produces - and _rebase_onto's finally must still abort."""
    sd = tmp_path / "state"
    configure(monkeypatch, tmp_path, f'[install]\nstate_dir = "{sd.as_posix()}"\n'
                                     "[queue]\ncommit_status = true\n")
    path = write_directive(repo, "# Shared\n\nBody.\n", name="Shared_Directive.md")
    run_git(repo, "add", "docs/directives/Shared_Directive.md")
    run_git(repo, "commit", "-q", "-m", "add shared directive")
    run_git(repo, "push", "-q", "origin", "main")
    peer = _clone_origin(repo, tmp_path, "peer")
    peer_path = peer / "docs" / "directives" / "Shared_Directive.md"

    now_a = "2026-09-19 14:00"
    now_b = "2026-09-19 14:05"
    store.update_status(path, repo, "Queued", None, "robert-claude", now=now_a)
    store.update_status(peer_path, peer, "Queued", None, "robert-claude", now=now_b)
    run_git(peer, "push", "-q", "origin", "main")   # peer wins the race
    run_git(repo, "fetch", "-q", "origin")

    real_git = store.git

    def exploding_git(repo_root, *args, timeout=None):
        if args[:2] == ("rebase", "--continue"):
            raise subprocess.TimeoutExpired(cmd="git rebase --continue", timeout=60)
        return real_git(repo_root, *args, timeout=timeout)

    monkeypatch.setattr(store, "git", exploding_git)
    local_head_before = run_git(repo, "rev-parse", "HEAD").strip()

    with pytest.raises(subprocess.TimeoutExpired):
        store._rebase_onto(repo, "origin/main")

    _assert_clean_no_rebase_or_merge(repo)
    assert run_git(repo, "rev-parse", "HEAD").strip() == local_head_before


def test_local_git_calls_default_to_the_local_timeout(repo, monkeypatch):
    """Every blocking git() call is bounded: a bare call gets LOCAL_GIT_TIMEOUT;
    an explicit timeout (fetch/push) passes through unchanged."""
    timeouts = []
    real_popen = subprocess.Popen

    class Recorder:
        def __init__(self, *args, **kwargs):
            self._proc = real_popen(*args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._proc, name)

        def communicate(self, timeout=None):
            timeouts.append(timeout)
            return self._proc.communicate(timeout=timeout)

    monkeypatch.setattr(store.subprocess, "Popen", Recorder)
    store.git(repo, "status")
    store.git(repo, "fetch", "origin", timeout=store.FETCH_TIMEOUT)
    assert timeouts == [store.LOCAL_GIT_TIMEOUT, store.FETCH_TIMEOUT]


def test_an_alive_but_overlong_holder_is_taken_over(repo, capsys):
    """A holder still ALIVE past LOCK_MAX_HOLD has hung, not worked (2026-09-28:
    a pythonw pulse blocked on its own hung `git commit -e` held the queue
    lock for hours while every contender timed out). The lock file's mtime is
    the hold's start; past the limit the next contender takes the file over."""
    holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        lock = store.QueueLock(repo, timeout=5)
        lock._path.parent.mkdir(parents=True, exist_ok=True)
        lock._path.write_text(str(holder.pid), encoding="ascii")
        t = time.time() - store.LOCK_MAX_HOLD - 5
        os.utime(lock._path, (t, t))

        lock.acquire()
        try:
            assert lock._path.read_text(encoding="ascii").strip() == str(os.getpid())
        finally:
            lock.release()
        err = capsys.readouterr().err
        assert "treating the holder as hung" in err
        assert str(holder.pid) in err
    finally:
        holder.kill()
        holder.wait()


def test_an_alive_recent_holder_is_still_waited_on(repo):
    """The max-hold rule must not weaken the live-holder case: a live pid whose
    hold is still young gets the same wait-and-timeout as before."""
    holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        lock = store.QueueLock(repo, timeout=1)
        lock._path.parent.mkdir(parents=True, exist_ok=True)
        lock._path.write_text(str(holder.pid), encoding="ascii")
        with pytest.raises(TimeoutError):
            lock.acquire()
        assert lock._path.read_text(encoding="ascii").strip() == str(holder.pid)
        lock._path.unlink()
    finally:
        holder.kill()
        holder.wait()


def test_a_hung_holder_takeover_aborts_a_stray_rebase_first(repo, monkeypatch):
    """The takeover runs _abort_stray_rebase_or_merge BEFORE unlinking the lock
    file - the hung holder may have left the checkout mid-rebase, and the abort
    has to see the lock still in place (best-effort, so a failed abort never
    blocks the takeover itself)."""
    lock = store.QueueLock(repo, timeout=5)
    calls = []
    real_abort = store._abort_stray_rebase_or_merge

    def recorder(repo_root):
        assert lock._path.exists()          # abort runs before the unlink
        calls.append(repo_root)
        real_abort(repo_root)

    monkeypatch.setattr(store, "_abort_stray_rebase_or_merge", recorder)
    holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        lock._path.parent.mkdir(parents=True, exist_ok=True)
        lock._path.write_text(str(holder.pid), encoding="ascii")
        t = time.time() - store.LOCK_MAX_HOLD - 5
        os.utime(lock._path, (t, t))
        lock.acquire()
        try:
            assert calls == [repo]
        finally:
            lock.release()
    finally:
        holder.kill()
        holder.wait()
