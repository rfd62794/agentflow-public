import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from directive_queue_mcp import store, worktree, worktree_refs
from tests_queue.conftest import run_git


def _bulk_commits(repo: Path, count: int) -> None:
    """`count` empty commits on main in ONE git process.

    A per-commit `git commit` loop pays a full subprocess spawn per commit -
    400 of them was ~30 s on Windows, the suite's slowest test by 2.5x.
    `git fast-import` builds the identical history off stdin in well under a
    second; the test still pins "400 commits behind", only how the commits get
    made changes."""
    # The first commit needs an explicit `from` onto main's current tip -
    # fast-import refuses to parent an existing branch implicitly. Every
    # later commit on the ref chains off the previous one automatically.
    base = run_git(repo, "rev-parse", "main").strip()
    stream = "".join(
        "commit refs/heads/main\n"
        "committer test <test@example.com> 1700000000 +0000\n"
        f"data {len(msg)}\n{msg}\n"
        + (f"from {base}\n" if i == 0 else "")
        for i, msg in enumerate(f"main {i}" for i in range(count)))
    # Bytes, not text: text mode would translate \n to \r\n on Windows and
    # corrupt the stream ("branch name doesn't conform" on refs/heads/main\r).
    subprocess.run(["git", "-C", str(repo), "fast-import", "--quiet"],
                   input=stream.encode(), check=True, capture_output=True)


def test_slug_and_branch_name():
    assert worktree.slugify("Phase_12 UI Refactor!") == "phase-12-ui-refactor"
    assert worktree.branch_name("VoidDrift", "Phase_12_Directive.md") == "directive/voiddrift-phase-12-directive"


def test_the_repo_fixture_is_a_clean_copy_with_a_working_origin(repo, tmp_path):
    """The session-template copy: exactly the template's one commit (no commit
    another repo-using test made can leak in), its own bare origin under
    tmp_path, and fetch/push still work against the copied bare."""
    assert run_git(repo, "rev-list", "--count", "HEAD").strip() == "1"
    assert run_git(repo, "remote", "get-url", "origin").strip() == \
        str(tmp_path / "origin.git")
    run_git(repo, "fetch", "-q", "origin")          # file:// against the copied bare
    run_git(repo, "push", "-q", "origin", "main")


def test_a_stem_slug_of_40_chars_or_fewer_keeps_todays_name(repo):
    """Existing branch names must not shift: every in-flight directive's recorded
    branch was cut under the plain slug rule."""
    assert worktree.slugify("Auto_untested-module-ts-src-engine-paper") == (
        "auto-untested-module-ts-src-engine-paper")
    assert len("auto-untested-module-ts-src-engine-paper") == 40
    assert worktree.branch_name("RFDGameStudio", "Auto_untested-module-ts-src-engine-paper.md") == (
        "directive/rfdgamestudio-auto-untested-module-ts-src-engine-paper")


def test_colliding_long_stems_get_distinct_branch_names():
    """The two stems below both slug-cut to the same 40-char branch on 2026-09-22
    and the second directive could never dispatch. Over 40 chars the name keeps a
    readable 33-char prefix plus 6 hex of sha1(stem)."""
    first = worktree.branch_name(
        "RFDGameStudio", "Auto_untested-module-ts-src-engine-paperdoll-colorresolution-ts.md")
    second = worktree.branch_name(
        "RFDGameStudio", "Auto_untested-module-ts-src-engine-paper-proportionpresets-ts.md")
    assert first != second
    import hashlib
    expected = hashlib.sha1(
        "Auto_untested-module-ts-src-engine-paperdoll-colorresolution-ts".encode("utf-8")
    ).hexdigest()[:6]
    assert first == f"directive/rfdgamestudio-auto-untested-module-ts-src-engin-{expected}"
    # deterministic: the same file always maps to the same branch
    assert worktree.branch_name(
        "RFDGameStudio", "Auto_untested-module-ts-src-engine-paperdoll-colorresolution-ts.md"
    ) == first


def test_create_worktree_makes_branch_and_folder(repo, tmp_path):
    root = tmp_path / "wt"
    path = worktree.create_worktree(repo, "directive/demo-x", "main", root)
    assert path == root / "DemoRepo--demo-x"
    assert (path / "README.md").exists()
    assert store.branch_exists(repo, "directive/demo-x")


def test_mark_owned_stamps_the_admin_dir_and_stays_out_of_git_status(repo, tmp_path):
    """The done_worktrees janitor reaps only trees the queue provably made
    (2026-12-14 ExampleMCP loss): service._dispatch stamps the marker after
    create_worktree; it sits in the git admin dir and names this very path."""
    from directive_queue_mcp import worktree_owner
    path = worktree.create_worktree(repo, "directive/demo-x", "main", tmp_path / "wt")
    assert not worktree_owner.owned_by_queue(path)          # not stamped yet
    assert worktree_owner.mark_owned(path, "directive/demo-x")
    admin = worktree_owner.admin_dir_of(path)
    assert admin is not None and (admin / worktree_owner.OWNER_MARKER).is_file()
    assert worktree_owner.owned_by_queue(path)
    assert run_git(path, "status", "--porcelain", "--ignored").strip() == ""


def test_a_hand_made_worktree_carries_no_ownership_marker(repo, tmp_path):
    from directive_queue_mcp import worktree_owner
    path = tmp_path / "wt" / "DemoRepo--by-hand"
    run_git(repo, "worktree", "add", "-b", "by-hand", str(path), "main")
    assert not worktree_owner.owned_by_queue(path)
    assert not worktree_owner.owned_by_queue(tmp_path / "nowhere")
    assert not worktree_owner.mark_owned(tmp_path / "nowhere", "x")


def test_is_valid_branch_name(repo):
    assert worktree.is_valid_branch_name(repo, "directive/agentflow-small-fixes") is True
    assert worktree.is_valid_branch_name(repo, "TBD - filled in after triage") is False
    assert worktree.is_valid_branch_name(repo, "") is False
    assert worktree.is_valid_branch_name(repo, None) is False


def test_create_worktree_refuses_existing_branch(repo, tmp_path):
    worktree.create_worktree(repo, "directive/demo-x", "main", tmp_path / "wt")
    with pytest.raises(worktree.WorktreeError, match="already exists"):
        worktree.create_worktree(repo, "directive/demo-x", "main", tmp_path / "wt2")


def test_create_worktree_reports_bad_base(repo, tmp_path):
    with pytest.raises(worktree.WorktreeError):
        worktree.create_worktree(repo, "directive/demo-y", "no-such-branch", tmp_path / "wt")


def test_reuse_returns_the_existing_worktree(repo, tmp_path):
    """Retrying a directive that already ran must continue on its branch. Without this,
    every retry of a previously-dispatched directive failed on "branch already exists" -
    including the Telegram retry, where restarting stuck work is the entire point."""
    root = tmp_path / "wt"
    first = worktree.create_worktree(repo, "directive/demo-x", "main", root)
    (first / "work.txt").write_text("progress so far", encoding="utf-8")

    again = worktree.create_worktree(repo, "directive/demo-x", "main", root, reuse=True)
    assert again == first
    assert (again / "work.txt").read_text(encoding="utf-8") == "progress so far"


def test_reuse_reattaches_when_the_folder_is_gone_but_the_branch_remains(repo, tmp_path):
    root = tmp_path / "wt"
    path = worktree.create_worktree(repo, "directive/demo-x", "main", root)
    worktree.git(repo, "worktree", "remove", "--force", str(path))
    assert not path.exists() and store.branch_exists(repo, "directive/demo-x")

    again = worktree.create_worktree(repo, "directive/demo-x", "main", root, reuse=True)
    assert again.is_dir()
    assert store.branch_exists(repo, "directive/demo-x")


def test_reuse_is_opt_in(repo, tmp_path):
    """The default must still refuse, so an unrelated directive that happens to slugify
    to the same branch cannot silently adopt another's work."""
    worktree.create_worktree(repo, "directive/demo-x", "main", tmp_path / "wt")
    with pytest.raises(worktree.WorktreeError, match="already exists"):
        worktree.create_worktree(repo, "directive/demo-x", "main", tmp_path / "wt2")


def test_a_fresh_worktree_branch_tracks_nothing(repo, tmp_path, monkeypatch):
    """`git worktree add -b` on a remote-tracking base sets the new branch's
    upstream to that base (branch.autoSetupMerge) - a run that dies before its
    first `push -u` leaves the dispatch branch tracking origin/main forever.
    --no-track gives it no upstream; the dispatch's own push sets the real one
    (Small_Fixes_5 (c))."""
    calls = []
    ok = SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(worktree, "git",
                        lambda root, *args, **kw: calls.append(args) or ok)
    worktree.create_worktree(repo, "directive/demo-x", "origin/main", tmp_path / "wt")
    assert calls == [("worktree", "add", "--no-track", "-b", "directive/demo-x",
                      str(tmp_path / "wt" / "DemoRepo--demo-x"), "origin/main")]


def test_the_reuse_path_reattaches_without_no_track(repo, tmp_path, monkeypatch):
    """The reuse path re-attaches an EXISTING branch - no -b, so no tracking is
    ever set; its argv is unchanged (regression for the same Small_Fixes_5
    (c) change)."""
    run_git(repo, "branch", "directive/demo-x")
    calls = []
    ok = SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(worktree, "git",
                        lambda root, *args, **kw: calls.append(args) or ok)
    worktree.create_worktree(repo, "directive/demo-x", "main", tmp_path / "wt", reuse=True)
    adds = [args for args in calls if args[:2] == ("worktree", "add")]
    assert adds == [("worktree", "add",
                     str(tmp_path / "wt" / "DemoRepo--demo-x"), "directive/demo-x")]


# --- catch-up for a reused branch --------------------------------------------------
# 2026-09-23: the laptop's re-dispatch of Copier_Golden_Paths reused a branch that
# was 4 commits behind origin - the Tower's rescue work was on origin/<branch> and
# the resumed run never saw it. A strictly-ahead remote twin now fast-forwards the
# branch (and a clean worktree) before the run starts; diverged or dirty states are
# reported and left alone.


def _push_remote_work(repo, branch, filename="remote-work.txt"):
    """A peer install's commit on <remote>/<branch>: clone the fixture's bare
    origin, commit on the branch, push - the catch-up's fetch then sees a
    genuinely moved remote ref."""
    bare = run_git(repo, "remote", "get-url", "origin").strip()
    peer = repo.parent.parent / "peer"
    run_git(repo.parent.parent, "clone", "-q", bare, str(peer))
    run_git(peer, "checkout", "-q", branch)
    (peer / filename).write_text("the sibling install moved on\n", encoding="utf-8")
    run_git(peer, "add", filename)
    run_git(peer, "commit", "-q", "-m", "peer work")
    run_git(peer, "push", "-q", "origin", f"HEAD:{branch}")


def test_reuse_fast_forwards_a_strictly_ahead_remote_twin(repo, tmp_path):
    """The incident shape: the first attempt's branch exists, a peer pushed more
    work to its remote twin, and the worktree is clean - catch up, then run."""
    root = tmp_path / "wt"
    worktree.create_worktree(repo, "directive/demo-x", "main", root)
    run_git(repo, "push", "-q", "origin", "directive/demo-x")
    _push_remote_work(repo, "directive/demo-x")

    notes = []
    again = worktree.create_worktree(repo, "directive/demo-x", "main", root,
                                     reuse=True, note_out=notes)

    remote_tip = run_git(repo, "rev-parse", "origin/directive/demo-x").strip()
    assert run_git(repo, "rev-parse", "directive/demo-x").strip() == remote_tip
    assert (again / "remote-work.txt").exists()
    assert notes == ["fast-forwarded 1 commit(s) to origin/directive/demo-x"]


def test_reuse_leaves_a_diverged_branch_alone(repo, tmp_path):
    """Both sides moved: never rebase, never reset - the local work stays put
    and the note reports the divergence for a human to resolve."""
    root = tmp_path / "wt"
    path = worktree.create_worktree(repo, "directive/demo-x", "main", root)
    run_git(repo, "push", "-q", "origin", "directive/demo-x")
    _push_remote_work(repo, "directive/demo-x")
    (path / "local-work.txt").write_text("the first attempt's work\n", encoding="utf-8")
    run_git(path, "add", "local-work.txt")
    run_git(path, "commit", "-q", "-m", "local work")
    local_tip = run_git(repo, "rev-parse", "directive/demo-x").strip()

    notes = []
    again = worktree.create_worktree(repo, "directive/demo-x", "main", root,
                                     reuse=True, note_out=notes)

    assert run_git(repo, "rev-parse", "directive/demo-x").strip() == local_tip
    assert (again / "local-work.txt").exists()
    assert not (again / "remote-work.txt").exists()
    assert notes == [
        "not fast-forwarded: directive/demo-x has diverged from origin/directive/demo-x"]


def test_reuse_leaves_a_dirty_worktree_alone(repo, tmp_path):
    """Uncommitted tracked work in a reused worktree could clash with the
    merge, so the branch stays and the note names the dirty state."""
    root = tmp_path / "wt"
    path = worktree.create_worktree(repo, "directive/demo-x", "main", root)
    run_git(repo, "push", "-q", "origin", "directive/demo-x")
    _push_remote_work(repo, "directive/demo-x")
    (path / "README.md").write_text("unsaved edits\n", encoding="utf-8")
    local_tip = run_git(repo, "rev-parse", "directive/demo-x").strip()

    notes = []
    again = worktree.create_worktree(repo, "directive/demo-x", "main", root,
                                     reuse=True, note_out=notes)

    assert run_git(repo, "rev-parse", "directive/demo-x").strip() == local_tip
    assert not (again / "remote-work.txt").exists()
    assert notes == [("not fast-forwarded: origin/directive/demo-x is 1 commit(s) "
                      "ahead but the reused worktree is dirty")]


def test_reuse_fast_forwards_past_untracked_files(repo, tmp_path):
    """The drain's .devin-scratch/ case in the catch-up lane: untracked files
    alone are not dirt a fast-forward could lose, so it still runs."""
    root = tmp_path / "wt"
    path = worktree.create_worktree(repo, "directive/demo-x", "main", root)
    run_git(repo, "push", "-q", "origin", "directive/demo-x")
    _push_remote_work(repo, "directive/demo-x")
    scratch = path / ".devin-scratch" / "tmp"
    scratch.mkdir(parents=True)
    (scratch / "note.txt").write_text("left behind\n", encoding="utf-8")

    notes = []
    again = worktree.create_worktree(repo, "directive/demo-x", "main", root,
                                     reuse=True, note_out=notes)

    remote_tip = run_git(repo, "rev-parse", "origin/directive/demo-x").strip()
    assert run_git(repo, "rev-parse", "directive/demo-x").strip() == remote_tip
    assert (again / "remote-work.txt").exists()
    assert (scratch / "note.txt").exists()
    assert notes == ["fast-forwarded 1 commit(s) to origin/directive/demo-x"]


def test_reuse_never_merges_into_a_detached_worktree(repo, tmp_path):
    """The folder at the expected path is not proof it holds this branch: a
    detached HEAD (a hand-inspected worktree) must not get a merge under it."""
    root = tmp_path / "wt"
    path = worktree.create_worktree(repo, "directive/demo-x", "main", root)
    run_git(repo, "push", "-q", "origin", "directive/demo-x")
    _push_remote_work(repo, "directive/demo-x")
    run_git(path, "checkout", "-q", "--detach")
    local_tip = run_git(repo, "rev-parse", "directive/demo-x").strip()

    notes = []
    worktree.create_worktree(repo, "directive/demo-x", "main", root,
                             reuse=True, note_out=notes)

    assert run_git(repo, "rev-parse", "directive/demo-x").strip() == local_tip
    assert notes == [("not fast-forwarded: origin/directive/demo-x is 1 commit(s) "
                      "ahead but DemoRepo--demo-x has a detached HEAD checked out")]


def test_reuse_reattaches_onto_the_caught_up_branch(repo, tmp_path):
    """The branch outlived its worktree: catch-up moves the branch ref, then
    the re-attach checks out the new tip."""
    root = tmp_path / "wt"
    path = worktree.create_worktree(repo, "directive/demo-x", "main", root)
    run_git(repo, "push", "-q", "origin", "directive/demo-x")
    worktree.git(repo, "worktree", "remove", "--force", str(path))
    _push_remote_work(repo, "directive/demo-x")

    notes = []
    again = worktree.create_worktree(repo, "directive/demo-x", "main", root,
                                     reuse=True, note_out=notes)

    remote_tip = run_git(repo, "rev-parse", "origin/directive/demo-x").strip()
    assert run_git(repo, "rev-parse", "directive/demo-x").strip() == remote_tip
    assert (again / "remote-work.txt").exists()
    assert notes == ["fast-forwarded 1 commit(s) to origin/directive/demo-x"]


def test_reuse_with_no_remote_twin_is_unchanged(repo, tmp_path):
    """The common case: no remote carries the branch, so nothing is fetched
    into it and the note stays empty - exactly today's behavior."""
    root = tmp_path / "wt"
    first = worktree.create_worktree(repo, "directive/demo-x", "main", root)
    (first / "work.txt").write_text("progress so far", encoding="utf-8")

    notes = []
    again = worktree.create_worktree(repo, "directive/demo-x", "main", root,
                                     reuse=True, note_out=notes)
    assert again == first and notes == []


# --- fetching the ref the add must resolve -------------------------------------
# 2026-10-12: two dispatches to personal-laptop (RepoMan_Output_Gates,
# Tiered_Dispatch_Escalation) died at worktree creation on `fatal: invalid
# reference: directive/<branch>` - the recorded branch had been pushed to
# canonical after that clone's last fetch and nothing fetched it before the
# add. A reuse branch that resolves nowhere is now fetched per remote
# (canonical first, remotes_to_check fallback, 30s each), a remote-only branch
# gets a deterministic local head, and a still-unresolvable ref raises a named
# WorktreeError instead of a silent shadow branch or raw git stderr.


def _push_new_remote_branch(repo, branch, filename="remote-work.txt"):
    """A peer install's NEW branch on origin the fixture repo has never
    fetched: clone the bare, cut the branch there, commit, push - the
    'exists only on a remote' half of tonight's incident."""
    bare = run_git(repo, "remote", "get-url", "origin").strip()
    peer = repo.parent.parent / "peer"
    run_git(repo.parent.parent, "clone", "-q", bare, str(peer))
    run_git(peer, "checkout", "-q", "-b", branch)
    (peer / filename).write_text("the sibling install moved on\n", encoding="utf-8")
    run_git(peer, "add", filename)
    run_git(peer, "commit", "-q", "-m", "peer work")
    run_git(peer, "push", "-q", "origin", branch)


def test_reuse_fetches_a_branch_pushed_after_the_last_fetch(repo, tmp_path):
    """The incident shape: the recorded branch exists only on a remote the
    clone has not fetched since the push. No local head, no tracking ref -
    the fetch brings it down, the attach lands on the peer's tip, and the
    peer's commit is in the worktree (a fresh same-named branch cut at main
    would silently shadow that work)."""
    _push_new_remote_branch(repo, "directive/demo-x")
    assert not store.branch_exists(repo, "directive/demo-x")   # never fetched

    again = worktree.create_worktree(repo, "directive/demo-x", "main",
                                     tmp_path / "wt", reuse=True)

    remote_tip = run_git(repo, "rev-parse", "origin/directive/demo-x").strip()
    assert run_git(repo, "rev-parse",
                   "refs/heads/directive/demo-x").strip() == remote_tip
    assert (again / "remote-work.txt").exists()


def test_a_remote_only_tracking_ref_gets_a_deterministic_local_head(repo, tmp_path):
    """The other half of tonight's failure: refs/remotes/origin/<branch> IS
    there (an earlier fetch brought it) but no refs/heads/<branch> - the
    bare-name `worktree add` leaned on git's remote-guessing, the
    version/config-dependent step that produced 'invalid reference'. The
    head is materialized deterministically instead."""
    path = worktree.create_worktree(repo, "directive/demo-x", "main", tmp_path / "wt")
    run_git(repo, "push", "-q", "origin", "directive/demo-x")
    worktree.git(repo, "worktree", "remove", "--force", str(path))
    run_git(repo, "branch", "-q", "-D", "directive/demo-x")   # only the tracking ref is left
    assert store.branch_exists(repo, "directive/demo-x")
    assert worktree.git(repo, "rev-parse", "--verify", "--quiet",
                        "refs/heads/directive/demo-x").returncode == 1

    again = worktree.create_worktree(repo, "directive/demo-x", "main",
                                     tmp_path / "wt", reuse=True)

    remote_tip = run_git(repo, "rev-parse", "origin/directive/demo-x").strip()
    assert run_git(repo, "rev-parse",
                   "refs/heads/directive/demo-x").strip() == remote_tip
    assert again.is_dir() and (again / "README.md").exists()


def test_a_declared_base_pushed_after_the_last_fetch_resolves_remote(repo, tmp_path):
    """The stacked-row shape: `Base branch` names a `directive/<parent>` a
    peer pushed after the clone's last fetch - the `-b` add used to die on
    `invalid reference`. The base resolves to the fetched <remote>/<base>
    and the new worktree lands at that tip."""
    _push_new_remote_branch(repo, "directive/base-x", filename="base-work.txt")
    assert not store.branch_exists(repo, "directive/base-x")

    path = worktree.create_worktree(repo, "directive/demo-y", "directive/base-x",
                                    tmp_path / "wt")

    remote_tip = run_git(repo, "rev-parse", "origin/directive/base-x").strip()
    assert run_git(repo, "rev-parse", "directive/demo-y").strip() == remote_tip
    assert (path / "base-work.txt").exists()


def test_an_unreachable_remote_fails_with_an_actionable_error(repo, tmp_path):
    """A dead remote ends the fetch round; the dispatch then gets the named,
    actionable error - the ref, the remotes tried and the remedy - never the
    raw `fatal: invalid reference` the two Blocked rows carried tonight."""
    run_git(repo, "remote", "set-url", "origin", str(tmp_path / "gone.git"))

    with pytest.raises(worktree.WorktreeError,
                       match="cannot resolve 'directive/demo-x'") as exc:
        worktree.create_worktree(repo, "directive/demo-x", "main",
                                 tmp_path / "wt", reuse=True)

    text = str(exc.value)
    assert "origin" in text                       # the remotes tried
    assert "invalid reference" not in text
    assert "push the branch" in text and "Branch row" in text


def test_the_ref_fetch_is_bounded_at_30s(repo, tmp_path, monkeypatch):
    """The 30s bound is pinned without a real wait: the suite's established
    `git` seam fakes a TimeoutExpired, which means "try the next remote" -
    here ending in the same actionable error, having tried each with
    timeout=REF_FETCH_TIMEOUT."""
    calls = []

    def fake_git(root, *args, **kw):
        calls.append((args, kw))
        if args[0] == "fetch":
            raise subprocess.TimeoutExpired(args, kw.get("timeout"))
        return store.git(root, *args, **kw)

    monkeypatch.setattr(worktree_refs, "git", fake_git)

    with pytest.raises(worktree.WorktreeError,
                       match="cannot resolve 'directive/demo-x'"):
        worktree.create_worktree(repo, "directive/demo-x", "main",
                                 tmp_path / "wt", reuse=True)

    fetches = [c for c in calls if c[0][0] == "fetch"]
    assert fetches and all(c[1]["timeout"] == worktree_refs.REF_FETCH_TIMEOUT
                           for c in fetches)
    assert worktree_refs.REF_FETCH_TIMEOUT == 30


def test_the_fetch_order_puts_canonical_first(repo):
    """canonical answers before the remotes_to_check fallback - the
    forkcopy/mirror is the fallback, never the first pick."""
    assert worktree_refs._remote_order(repo, "upstream") == ["upstream", "origin"]
    assert worktree_refs._remote_order(repo, "origin") == ["origin"]
    assert worktree_refs._remote_order(repo, None) == ["origin"]


def test_a_remote_only_head_prefers_canonicals_tracking_ref(repo, tmp_path):
    """Two remotes carry the branch at different tips: the materialized head
    tracks canonical's copy, not the first remotes_to_check hit."""
    run_git(repo, "checkout", "-q", "-b", "directive/demo-x")
    (repo / "w.txt").write_text("v1\n", encoding="utf-8")
    run_git(repo, "add", "w.txt")
    run_git(repo, "commit", "-q", "-m", "v1")
    run_git(repo, "push", "-q", "origin", "directive/demo-x")   # origin's copy: v1
    bare = tmp_path / "second.git"
    run_git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    run_git(repo, "remote", "add", "upstream", str(bare))
    (repo / "w2.txt").write_text("v2\n", encoding="utf-8")
    run_git(repo, "add", "w2.txt")
    run_git(repo, "commit", "-q", "-m", "v2")
    run_git(repo, "push", "-q", "upstream", "directive/demo-x")  # canonical: v2
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "branch", "-q", "-D", "directive/demo-x")      # remote-only now

    assert worktree_refs.branch_resolved(repo, "directive/demo-x", True,
                                         canonical="upstream")

    assert run_git(repo, "rev-parse", "refs/heads/directive/demo-x").strip() == \
        run_git(repo, "rev-parse", "refs/remotes/upstream/directive/demo-x").strip()


def test_the_resolving_path_pays_no_fetch(repo, tmp_path, monkeypatch):
    """The common case - a fresh worktree on an already-resolving base - must
    not spend a network call: no fetch is issued before the add."""
    calls = []
    real = worktree_refs.git

    def spy(root, *args, **kw):
        calls.append(args)
        return real(root, *args, **kw)

    monkeypatch.setattr(worktree_refs, "git", spy)

    worktree.create_worktree(repo, "directive/demo-x", "main", tmp_path / "wt")

    assert [c for c in calls if c[0] == "fetch"] == []


def test_a_rolled_back_attempt_falls_through_to_a_fresh_cut(repo, tmp_path):
    """The requeue regression the fetch round introduced: a rolled-back first
    attempt (`remove_worktree` ran `git branch -D`, nothing was pushed) leaves
    the queue row's recorded Branch resolving nowhere. A reachable remote's
    "no such ref" is authoritative absence, not an outage - the retry takes
    the same fresh cut at base the pre-fetch code always made, instead of
    dying on "cannot resolve ... clear the directive's Branch row"."""
    assert not store.branch_exists(repo, "directive/demo-x")   # recorded, then rolled back

    path = worktree.create_worktree(repo, "directive/demo-x", "main",
                                    tmp_path / "wt", reuse=True)

    assert path.is_dir() and (path / "README.md").exists()
    assert store.branch_exists(repo, "directive/demo-x")


def test_a_branch_absent_on_every_reachable_remote_resolves_false(repo):
    """The branch_resolved half of the same rule: every remote answered and
    none carries the branch, so the caller may cut it - only a fetch round
    no remote answered raises."""
    assert worktree_refs.branch_resolved(repo, "directive/demo-x", True) is False


def test_the_tracking_ref_is_rechecked_even_when_the_fetch_fails(repo, tmp_path,
                                                                 monkeypatch):
    """A concurrent fetch's .git lock can fail `git fetch` while the ref it
    raced in still landed - the tracking ref is re-checked whatever the
    return code, so a failed-but-landed fetch still resolves instead of
    being read as absent."""
    _push_new_remote_branch(repo, "directive/demo-x")
    real = worktree_refs.git

    def lying_git(root, *args, **kw):
        result = real(root, *args, **kw)
        if args[0] == "fetch":
            result = subprocess.CompletedProcess(
                result.args, 128, result.stdout, "fatal: cannot lock ref")
        return result

    monkeypatch.setattr(worktree_refs, "git", lying_git)

    path = worktree.create_worktree(repo, "directive/demo-x", "main",
                                    tmp_path / "wt", reuse=True)

    assert (path / "remote-work.txt").exists()


def test_a_hostile_ref_never_reaches_the_fetch_argv(repo, tmp_path, monkeypatch):
    """The declared base is free text reaching `git fetch <remote> -- <ref>`:
    a refspec (`x:refs/heads/y`, `+` to force it) writes a local ref, an
    option (`--upload-pack=<cmd>`) runs a command. Each hostile shape is
    rejected before a fetch argv is built - no file appears, no fetch runs,
    no local ref exists."""
    calls = []
    real = worktree_refs.git

    def spy(root, *args, **kw):
        calls.append(args)
        return real(root, *args, **kw)

    monkeypatch.setattr(worktree_refs, "git", spy)
    pwned = tmp_path / "PWNED"
    hostile = [f"--upload-pack=touch {pwned}",
               "x:refs/heads/injected",
               "+x:refs/heads/y",
               "with whitespace",
               "with..dots",
               "with@{brace"]

    for base in hostile:
        with pytest.raises(worktree.WorktreeError):
            worktree.create_worktree(repo, "directive/demo-x", base,
                                     tmp_path / "wt")

    assert not pwned.exists()
    assert [c for c in calls if c[0] == "fetch"] == []
    for ref in ("refs/heads/injected", "refs/heads/y"):
        assert worktree.git(repo, "rev-parse", "--verify", "--quiet",
                            ref).returncode != 0


def test_a_hostile_branch_is_rejected_before_the_fetch_round(repo, monkeypatch):
    """The same gate covers the reuse branch, not just the base: the recorded
    Branch row is validated upstream (is_valid_branch_name) but the ref that
    reaches the fetch argv is checked again here, where it is spent."""
    calls = []

    def fake_git(root, *args, **kw):
        calls.append(args)
        return store.git(root, *args, **kw)

    monkeypatch.setattr(worktree_refs, "git", fake_git)

    with pytest.raises(worktree.WorktreeError, match="not a valid ref"):
        worktree_refs.branch_resolved(repo, "x:refs/heads/injected", True)

    assert [c for c in calls if c[0] == "fetch"] == []


# --- resync: a reused branch behind its base gets a real merge -----------------
# 2026-09-25, Self_Propel_Defaults: a branch 423 commits behind main was
# redispatched stale because the catch-up only ever fast-forwarded to a remote
# twin and never looked at the base. The stale gate (service._dispatch) Blocks
# the too-far and conflicting cases; create_worktree itself merges the base in
# for the behind-but-clean middle ground, as the harness, before the agent runs.


def test_reuse_merges_a_behind_but_clean_base_in(repo, tmp_path):
    """The branch tip gains a real --no-ff merge commit of the base, made under
    the harness identity (verify.py's agentflow-verify), and the note says
    resynced."""
    root = tmp_path / "wt"
    path = worktree.create_worktree(repo, "directive/demo-x", "main", root)
    tip_before = run_git(repo, "rev-parse", "directive/demo-x").strip()
    # main moves ahead of the branch while the worktree sits checked out.
    (repo / "main-work.txt").write_text("meanwhile on main\n", encoding="utf-8")
    run_git(repo, "add", "main-work.txt")
    run_git(repo, "commit", "-q", "-m", "main moved on")

    notes = []
    worktree.create_worktree(repo, "directive/demo-x", "main", root,
                             reuse=True, note_out=notes)

    assert notes == ["resynced: merged main into directive/demo-x (1 commit(s), clean)"]
    log = run_git(repo, "log", "--format=%an|%P", "-1", "directive/demo-x")
    author, _, parents = log.partition("|")
    parents = parents.split()
    assert author == "agentflow-verify"
    assert len(parents) == 2                      # a real merge commit
    assert tip_before in parents                  # our own work stays first parent
    assert run_git(repo, "rev-parse", "main").strip() in parents
    assert (path / "main-work.txt").exists()      # the base's work arrived


def test_reuse_leaves_a_conflicting_branch_untouched(repo, tmp_path):
    """The gate's mirror: when the base merge conflicts on real code the resync
    refuses - the branch keeps its tip, the worktree stays clean, and the
    raised MergeConflictError is what _dispatch turns into the Blocked write."""
    root = tmp_path / "wt"
    path = worktree.create_worktree(repo, "directive/demo-x", "main", root)
    (path / "shared.txt").write_text("branch side\n", encoding="utf-8")
    run_git(path, "add", "shared.txt")
    run_git(path, "commit", "-q", "-m", "branch edit")
    tip_before = run_git(repo, "rev-parse", "directive/demo-x").strip()
    (repo / "shared.txt").write_text("main side\n", encoding="utf-8")
    run_git(repo, "add", "shared.txt")
    run_git(repo, "commit", "-q", "-m", "conflicting main edit")

    notes = []
    with pytest.raises(worktree.MergeConflictError,
                       match="code conflicts with main: shared.txt"):
        worktree.create_worktree(repo, "directive/demo-x", "main", root,
                                 reuse=True, note_out=notes)

    assert run_git(repo, "rev-parse", "directive/demo-x").strip() == tip_before
    assert run_git(path, "status", "--porcelain") == ""   # no half-merged state left


def test_reuse_merges_a_far_behind_clean_base_in(repo, tmp_path):
    """The 2026-09-30 bounce fix: hundreds of commits behind no longer Blocks -
    the verdict is ok and the resync merges the base in whatever the distance
    (max_behind survives only as the lint warning's threshold)."""
    root = tmp_path / "wt"
    worktree.create_worktree(repo, "directive/demo-x", "main", root)
    _bulk_commits(repo, 400)

    notes = []
    worktree.create_worktree(repo, "directive/demo-x", "main", root,
                             reuse=True, note_out=notes)

    assert notes == ["resynced: merged main into directive/demo-x (400 commit(s), clean)"]
    assert run_git(repo, "merge-base", "--is-ancestor", "main",
                   "directive/demo-x") == ""


def test_reuse_auto_resolves_a_queue_file_conflict(repo, tmp_path):
    """A conflict set entirely under docs/directives/ where the branch's side
    differs from the merge-base only inside the queue block is bookkeeping
    churn: the resync takes the base's copy of each and commits the merge."""
    queue_block = ("<!-- queue:start -->\n## Queue\n\n| Status | {status} |\n"
                   "<!-- queue:end -->")
    d = repo / "docs" / "directives"
    d.mkdir(parents=True, exist_ok=True)
    (d / "D.md").write_text("# Demo\n\nprose\n\n" + queue_block.format(status="Queued") + "\n",
                            encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "directive file")
    root = tmp_path / "wt"
    path = worktree.create_worktree(repo, "directive/demo-x", "main", root)
    # The branch's status write touched only the queue block.
    (path / "docs" / "directives" / "D.md").write_text(
        "# Demo\n\nprose\n\n" + queue_block.format(status="In progress") + "\n",
        encoding="utf-8")
    run_git(path, "commit", "-q", "-am", "branch status write")
    # Main's own write rewrote the same block differently.
    (d / "D.md").write_text("# Demo\n\nprose\n\n" + queue_block.format(status="Blocked") + "\n",
                            encoding="utf-8")
    run_git(repo, "commit", "-q", "-am", "main status write")
    main_copy = (d / "D.md").read_text(encoding="utf-8")

    notes = []
    worktree.create_worktree(repo, "directive/demo-x", "main", root,
                             reuse=True, note_out=notes)

    assert notes == [
        "resynced: merged main into directive/demo-x "
        "(1 commits; queue-file conflicts auto-resolved: docs/directives/D.md)"]
    assert (path / "docs" / "directives" / "D.md").read_text(encoding="utf-8") == main_copy
    log = run_git(repo, "log", "--format=%an|%P", "-1", "directive/demo-x")
    author, _, parents = log.partition("|")
    assert author == "agentflow-verify" and len(parents.split()) == 2


def test_reuse_resyncs_after_the_remote_twin_fast_forward(repo, tmp_path):
    """The verdict's tip moved under catch-up: the merge-tree check is re-run on
    the new tip rather than trusting a verdict computed on the old one, then
    the base merge still lands."""
    root = tmp_path / "wt"
    path = worktree.create_worktree(repo, "directive/demo-x", "main", root)
    run_git(repo, "push", "-q", "origin", "directive/demo-x")
    _push_remote_work(repo, "directive/demo-x")
    (repo / "main-work.txt").write_text("meanwhile on main\n", encoding="utf-8")
    run_git(repo, "add", "main-work.txt")
    run_git(repo, "commit", "-q", "-m", "main moved on")

    notes = []
    worktree.create_worktree(repo, "directive/demo-x", "main", root,
                             reuse=True, note_out=notes)

    assert notes == [
        "fast-forwarded 1 commit(s) to origin/directive/demo-x",
        "resynced: merged main into directive/demo-x (1 commit(s), clean)"]
    assert (path / "remote-work.txt").exists()
    assert (path / "main-work.txt").exists()


def test_reuse_never_merges_into_a_dirty_worktree(repo, tmp_path):
    """Uncommitted tracked work could be lost or tangled by the merge, so the
    resync refuses and names the dirty state."""
    root = tmp_path / "wt"
    path = worktree.create_worktree(repo, "directive/demo-x", "main", root)
    tip_before = run_git(repo, "rev-parse", "directive/demo-x").strip()
    (repo / "main-work.txt").write_text("meanwhile on main\n", encoding="utf-8")
    run_git(repo, "add", "main-work.txt")
    run_git(repo, "commit", "-q", "-m", "main moved on")
    (path / "README.md").write_text("unsaved edits\n", encoding="utf-8")

    notes = []
    worktree.create_worktree(repo, "directive/demo-x", "main", root,
                             reuse=True, note_out=notes)

    assert run_git(repo, "rev-parse", "directive/demo-x").strip() == tip_before
    assert notes == [("not resynced: the reused worktree has "
                      "uncommitted tracked changes")]


# --- shared, gitignored directories -------------------------------------------------
# Every TS directive dispatched on 2026-09-19/20 died the same way: the worktree has no
# node_modules (it is gitignored, so `git worktree add` never brings it), Devin ran
# `npx vitest`, npx tried to DOWNLOAD vitest, that needs a confirmation, and a
# non-interactive run rejects it. The log ends "rejected a tool call that requires
# confirmation". The agent never refused the work - it could not run the tests at all.


def test_worktree_gets_the_shared_node_modules(repo, tmp_path):
    (repo / "node_modules" / "vitest").mkdir(parents=True)
    path = worktree.create_worktree(repo, "directive/demo-x", "main", tmp_path / "wt")
    assert (path / "node_modules" / "vitest").is_dir(), "npx in the worktree must find the installed deps"


def test_a_repo_without_node_modules_is_fine(repo, tmp_path):
    # Python-only repos have none; that must not fail the dispatch.
    path = worktree.create_worktree(repo, "directive/demo-y", "main", tmp_path / "wt")
    assert path.is_dir()
    assert not (path / "node_modules").exists()


def test_linking_is_idempotent_for_a_reused_worktree(repo, tmp_path):
    (repo / "node_modules").mkdir()
    root = tmp_path / "wt"
    worktree.create_worktree(repo, "directive/demo-z", "main", root)
    again = worktree.create_worktree(repo, "directive/demo-z", "main", root, reuse=True)
    assert (again / "node_modules").exists()


def test_link_shared_dirs_reports_what_it_linked(repo, tmp_path):
    (repo / "node_modules").mkdir()
    dest = tmp_path / "dest"
    dest.mkdir()
    assert worktree.link_shared_dirs(repo, dest) == ["node_modules"]
    assert worktree.link_shared_dirs(repo, dest) == [], "already linked, nothing to do"


def test_a_nested_node_modules_is_linked_too(repo, tmp_path):
    """RFDGameStudio keeps its real dependencies in ts/node_modules (328 entries); the
    repo root has 1. Linking only the root would look like it worked and still leave
    `npx vitest` in ts/ with nothing to run."""
    import subprocess

    def git(*args):
        subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=True)

    (repo / "ts").mkdir()
    (repo / "ts" / "index.ts").write_text("export {};\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-q", "-m", "add ts")   # ts/ is tracked, as it is in the real repo
    (repo / "ts" / "node_modules" / "vitest").mkdir(parents=True)
    path = worktree.create_worktree(repo, "directive/demo-nested", "main", tmp_path / "wt")
    assert (path / "ts" / "node_modules" / "vitest").is_dir()


def test_nested_link_needs_its_parent_to_exist_in_the_worktree(repo, tmp_path):
    # ts/ is tracked, so it is in the worktree. A node_modules under an untracked dir
    # has nowhere to hang and must simply be skipped, not crash the dispatch.
    (repo / "untracked_dir" / "node_modules").mkdir(parents=True)
    path = worktree.create_worktree(repo, "directive/demo-orphan", "main", tmp_path / "wt")
    assert path.is_dir()
    assert not (path / "untracked_dir").exists()


def test_the_python_virtualenv_is_linked_too(repo, tmp_path):
    """Same failure as node_modules, one language over: .venv is gitignored, so a fresh
    worktree has none, `uv run pytest` tries to BUILD one, that downloads, the download
    needs a confirmation, and the non-interactive run is killed."""
    (repo / ".venv" / "Scripts").mkdir(parents=True)
    path = worktree.create_worktree(repo, "directive/demo-venv", "main", tmp_path / "wt")
    assert (path / ".venv" / "Scripts").is_dir()


def test_a_uv_projects_venv_is_not_shared(repo):
    """`uv run` in a worktree re-points the venv's editable installs at that worktree. With a
    junctioned .venv that rewrites the MAIN checkout's environment, which is left pointing at a
    folder deleted after the run (found 2026-09-21: "Uninstalled 3 / Installed 3" on every
    dispatch into AgentFlow). A uv project builds its own .venv from the uv cache instead."""
    (repo / ".venv").mkdir()
    (repo / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
    (repo / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (repo / "node_modules").mkdir()
    assert worktree.shared_dirs(repo) == ["node_modules"]


def test_a_venv_without_uv_is_still_shared(repo):
    (repo / ".venv").mkdir()
    assert worktree.shared_dirs(repo) == [".venv"]


def test_removing_a_worktree_leaves_nothing_behind(repo, tmp_path):
    """A removed worktree must not leave a shell directory holding only the links.

    Found 2026-09-21: five of the ten directories under .worktrees/ were not registered
    worktrees at all. Each held `.venv`, `node_modules` and `ts/` and nothing else — no
    `.git`, no source. `git worktree remove` will not delete a directory that still has
    the junctions in it, and remove_worktree ignores errors, so the shell survived
    silently. A reviewer sent to one of those paths reported "not a git repository",
    which reads like a broken checkout rather than a cleanup that did not finish.
    """
    (repo / "node_modules").mkdir()
    root = tmp_path / "wt"
    path = worktree.create_worktree(repo, "directive/demo-rm", "main", root)
    assert (path / "node_modules").exists()

    worktree.remove_worktree(repo, path, "directive/demo-rm")

    assert not path.exists(), "a removed worktree must not leave a directory behind"


def test_removing_a_worktree_drops_the_pool_junction_not_the_pool(repo, tmp_path):
    from directive_queue_mcp import venv_pool
    pool_venv = tmp_path / "state" / venv_pool.POOL_DIR / "r-abc" / ".venv"
    pool_venv.mkdir(parents=True)
    (pool_venv / "dep.py").write_text("x")
    path = worktree.create_worktree(repo, "directive/demo-pool", "main", tmp_path / "wt")
    assert venv_pool.link_venv(pool_venv, path)

    worktree.remove_worktree(repo, path, "directive/demo-pool")

    assert not path.exists()
    assert (pool_venv / "dep.py").is_file()         # the shared pool survived


def test_unlinking_does_not_touch_the_real_dependency_folder(repo, tmp_path):
    """Unlink must remove the link, never what it points at.

    This is the whole risk of using junctions: a recursive delete that follows one wipes
    the main checkout's node_modules, which is a far worse outcome than the orphan it was
    cleaning up.
    """
    (repo / "node_modules" / "vitest").mkdir(parents=True)
    dest = tmp_path / "dest"
    dest.mkdir()
    assert worktree.link_shared_dirs(repo, dest) == ["node_modules"]

    assert worktree.unlink_shared_dirs(dest) == ["node_modules"]

    assert not (dest / "node_modules").exists()
    assert (repo / "node_modules" / "vitest").is_dir(), "the real dependencies must survive"


def test_unlinking_ignores_a_directory_with_no_links(repo, tmp_path):
    dest = tmp_path / "dest"
    dest.mkdir()
    assert worktree.unlink_shared_dirs(dest) == []


def test_unlinking_drops_a_pool_venv_junction_but_not_the_pool(tmp_path):
    """`shared_dirs` skips `.venv` next to a uv.lock, which is exactly where a
    `[janitor.venv_share]` junction lives - without the explicit step, every
    removal path that relies on unlink_shared_dirs (kill, prewarm, janitor's
    pre-pass) ran `git worktree remove` with the pool link still inside."""
    from directive_queue_mcp import venv_pool
    pool_venv = tmp_path / "state" / venv_pool.POOL_DIR / "r-abc" / ".venv"
    pool_venv.mkdir(parents=True)
    (pool_venv / "dep.py").write_text("x")
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "uv.lock").write_text("locked")
    assert venv_pool.link_venv(pool_venv, dest)

    assert worktree.unlink_shared_dirs(dest) == [".venv"]

    assert not (dest / ".venv").exists()
    assert (pool_venv / "dep.py").is_file()      # the shared pool survived


def test_unlinking_leaves_a_real_venv_alone(tmp_path):
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "uv.lock").write_text("locked")
    (dest / ".venv").mkdir()
    assert worktree.unlink_shared_dirs(dest) == []
    assert (dest / ".venv").is_dir()


# --- gitignored generated files the manifest names ---------------------------------
# Same failure shape as node_modules, one level down: ts/src/games/game-metadata.json
# is gitignored and generated, so a fresh worktree lacks it, six vitest files fail
# with "Failed to resolve import", and generating it needs a command the
# non-interactive run refuses - two RFDGameStudio dispatches died there on
# 2026-09-23. A repo opts in by committing .agentflow/worktree-files, one
# repo-relative path per line.


def test_worktree_files_is_empty_without_a_manifest(repo):
    # Most repos have no manifest; that must read as "nothing to copy".
    assert worktree.worktree_files(repo) == []


def test_worktree_files_ignores_comments_and_blank_lines(repo):
    manifest = repo / ".agentflow" / "worktree-files"
    manifest.parent.mkdir()
    manifest.write_text(
        "# gitignored files a dispatch worktree needs\n"
        "\n"
        "build/meta.json\n"
        "   \n"
        "# generated nightly\n"
        "ts/src/games/game-metadata.json\n",
        encoding="utf-8")
    assert worktree.worktree_files(repo) == ["build/meta.json", "ts/src/games/game-metadata.json"]


def test_worktree_files_skips_paths_outside_the_repo(repo):
    """The manifest names files; it must never become a way to reach outside the
    repo - absolute paths, `..` segments and anything inside `.git` are refused."""
    manifest = repo / ".agentflow" / "worktree-files"
    manifest.parent.mkdir()
    manifest.write_text(
        "ok/kept.json\n"
        "../escape.json\n"
        "a/../escape.json\n"
        "C:/abs/windows.json\n"
        "/abs/posix.json\n"
        ".git/config\n"
        "nested/.git/hooks/x\n",
        encoding="utf-8")
    assert worktree.worktree_files(repo) == ["ok/kept.json"]


def test_copy_worktree_files_reports_what_it_copied(repo, tmp_path):
    (repo / "gen.json").write_text('{"v": 1}\n', encoding="utf-8")
    dest = tmp_path / "dest"
    dest.mkdir()
    assert worktree.copy_worktree_files(repo, dest, ["gen.json"]) == ["gen.json"]
    assert (dest / "gen.json").read_text(encoding="utf-8") == '{"v": 1}\n'


def test_copy_worktree_files_reads_the_manifest_when_no_paths_given(repo, tmp_path):
    manifest = repo / ".agentflow" / "worktree-files"
    manifest.parent.mkdir()
    manifest.write_text("gen.json\n", encoding="utf-8")
    (repo / "gen.json").write_text("{}\n", encoding="utf-8")
    dest = tmp_path / "dest"
    dest.mkdir()
    assert worktree.copy_worktree_files(repo, dest) == ["gen.json"]


def test_copy_worktree_files_skips_a_missing_source(repo, tmp_path):
    # The manifest can name a file the main checkout has not generated yet; the
    # agent may regenerate it, so a missing source is a skip, never a failure.
    dest = tmp_path / "dest"
    dest.mkdir()
    assert worktree.copy_worktree_files(repo, dest, ["not-generated.json"]) == []
    assert not (dest / "not-generated.json").exists()


def test_copy_worktree_files_never_overwrites_an_existing_target(repo, tmp_path):
    """A re-dispatch must not clobber what is already in the worktree - the file
    there may be the previous run's own regenerated output."""
    (repo / "gen.json").write_text("from main\n", encoding="utf-8")
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "gen.json").write_text("already here\n", encoding="utf-8")
    assert worktree.copy_worktree_files(repo, dest, ["gen.json"]) == []
    assert (dest / "gen.json").read_text(encoding="utf-8") == "already here\n"


def test_copy_worktree_files_refuses_a_path_outside_the_worktree(repo, tmp_path):
    dest = tmp_path / "dest"
    dest.mkdir()
    assert worktree.copy_worktree_files(repo, dest, ["../escape.json"]) == []
    assert not (tmp_path / "escape.json").exists()


def test_the_dispatch_path_copies_manifest_files(repo, tmp_path):
    """The game-metadata.json failure: a committed manifest names the gitignored
    generated file, and the worktree git builds has only tracked content - the
    copy is what puts it there, parents and all."""
    from tests_queue.conftest import run_git

    manifest = repo / ".agentflow" / "worktree-files"
    manifest.parent.mkdir()
    manifest.write_text("ts/src/games/game-metadata.json\n", encoding="utf-8")
    (repo / "ts").mkdir()
    (repo / "ts" / "index.ts").write_text("export {};\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "manifest and ts")
    # The generated file stays untracked - gitignored in a real repo - so the
    # worktree can only get it from the copy.
    (repo / "ts" / "src" / "games").mkdir(parents=True)
    (repo / "ts" / "src" / "games" / "game-metadata.json").write_text(
        '{"games": []}\n', encoding="utf-8")

    path = worktree.create_worktree(repo, "directive/demo-meta", "main", tmp_path / "wt")

    copied = path / "ts" / "src" / "games" / "game-metadata.json"
    assert copied.read_text(encoding="utf-8") == '{"games": []}\n'


def test_a_nested_copy_is_created_at_the_tracked_root(repo, tmp_path):
    """A missing parent under the worktree root is fine to create: the root is
    the tracked tree, so `freshdir/` is inside a git-tracked directory."""
    (repo / "freshdir").mkdir()
    (repo / "freshdir" / "gen.json").write_text("{}\n", encoding="utf-8")
    dest = tmp_path / "dest"
    dest.mkdir()
    assert worktree.copy_worktree_files(repo, dest, ["freshdir/gen.json"]) == ["freshdir/gen.json"]
    assert (dest / "freshdir" / "gen.json").read_text(encoding="utf-8") == "{}\n"


def test_a_nested_copy_is_refused_under_an_untracked_worktree_dir(repo, tmp_path):
    """Missing parents are created only inside a directory git tracks. A leftover
    dir a previous run made is in the worktree but tracked by nothing - creating
    `scratch/deep` under it would invent structure the branch does not have."""
    path = worktree.create_worktree(repo, "directive/demo-scratch", "main", tmp_path / "wt")
    (path / "scratch").mkdir()          # a previous run's leftover; git tracks nothing under it
    (repo / "scratch" / "deep").mkdir(parents=True)
    (repo / "scratch" / "deep" / "gen.json").write_text("{}\n", encoding="utf-8")

    assert worktree.copy_worktree_files(repo, path, ["scratch/deep/gen.json"]) == []
    assert not (path / "scratch" / "deep").exists()


# --- merged() measures the remote-tracking ref, not the stale local one --------
# 2026-09-23, tower-b: the checkout sat 126 commits behind upstream/main, so
# every upstream-merged directive read as unmerged and mark_done refused it.


def test_merged_resolves_via_the_remote_tracking_ref(repo):
    """The merge is on origin/main while local main never saw it — the
    remote-tracking ref is the measure."""
    from tests_queue.conftest import run_git

    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "w.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "w.txt")
    run_git(repo, "commit", "-q", "-m", "w")
    run_git(repo, "checkout", "-q", "main")
    before = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge demo", "directive/demo")
    run_git(repo, "push", "-q", "origin", "main")
    # The local ref rewinds to before the merge; the tracking ref keeps it.
    run_git(repo, "reset", "-q", "--hard", before)
    assert store.git(repo, "merge-base", "--is-ancestor",
                     "directive/demo", "main").returncode == 1
    assert worktree.merged(repo, "directive/demo", "main")


def test_merged_falls_back_to_the_local_ref_when_no_remote_carries_the_target(repo):
    """dev exists only locally: with no remote-tracking ref to measure, the
    local ref is the fallback."""
    from tests_queue.conftest import run_git

    run_git(repo, "checkout", "-q", "-b", "dev")      # never pushed
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "w.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "w.txt")
    run_git(repo, "commit", "-q", "-m", "w")
    run_git(repo, "checkout", "-q", "dev")
    assert not worktree.merged(repo, "directive/demo", "dev")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge demo", "directive/demo")
    run_git(repo, "checkout", "-q", "main")
    assert worktree.merged(repo, "directive/demo", "dev")


def test_is_merged_ignores_a_local_only_merge_once_a_remote_ref_exists(repo):
    """The remote-tracking ref is the measure when it exists: a merge committed
    locally but never pushed does not count until the remote carries it."""
    from tests_queue.conftest import run_git

    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "w.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "w.txt")
    run_git(repo, "commit", "-q", "-m", "w")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge demo", "directive/demo")
    # origin/main still points at the pre-merge tip.
    assert not store.is_merged(repo, "directive/demo", "main")
    run_git(repo, "push", "-q", "origin", "main")
    assert store.is_merged(repo, "directive/demo", "main")


# --- skeleton dirs and unregistered worktrees --------------------------------
# 2026-09-26 01:26: a dispatcher ran into C:\GitHub\.worktrees\RFDGameStudio--anycreature-...
# The directory existed but was NOT a git worktree: no .git file, only leftover
# node_modules and ts/ dirs after a cleanup. The dispatcher logged "not resynced:
# has a detached HEAD" (wrong diagnosis) and ran Devin in the skeleton, wasting the run.


def test_skeleton_dir_with_no_git_is_moved_aside_and_recreated(repo, tmp_path):
    """A skeleton directory without .git (leftover from cleanup) must not be reused.
    It is moved to _orphans and a fresh worktree is created on the branch."""
    from tests_queue.conftest import run_git

    root = tmp_path / "wt"
    # First create a valid worktree, push it, then simulate the orphan
    path = worktree.create_worktree(repo, "directive/demo-x", "main", root)
    run_git(repo, "push", "-q", "origin", "directive/demo-x")

    # Simulate an orphaned skeleton: directory exists without .git and not registered
    # Save what we need, then remove and recreate the skeleton
    saved_readme = (repo / "README.md").read_text(encoding="utf-8")

    # Remove the worktree (this removes the directory too)
    worktree.git(repo, "worktree", "remove", "--force", str(path))

    # Recreate just the skeleton directory with a simple file (no .git, not registered)
    path.mkdir(parents=True, exist_ok=True)
    (path / "leftover.txt").write_text("orphaned skeleton\n", encoding="utf-8")

    # Verify skeleton state: directory exists, no .git, not in worktree list
    assert path.exists() and not (path / ".git").exists()
    result = worktree.git(repo, "worktree", "list", "--porcelain")
    assert str(path) not in result.stdout

    # Now reuse should move it aside and create fresh
    notes = []
    again = worktree.create_worktree(repo, "directive/demo-x", "main", root,
                                     reuse=True, note_out=notes)

    assert again == path
    assert (again / ".git").exists()  # Now it's a real worktree
    orphan = root / "_orphans"
    assert orphan.exists()
    # The orphaned skeleton should be moved there with a timestamp
    orphans = list(orphan.iterdir())
    assert len(orphans) == 1
    assert "demo-x" in orphans[0].name
    # The moved orphan should contain the leftover file
    assert ((orphans[0] / "leftover.txt").read_text(encoding="utf-8") == "orphaned skeleton\n")


def test_registered_worktree_is_reused_unchanged(repo, tmp_path):
    """A valid registered worktree (with .git and in worktree list) must be reused."""
    root = tmp_path / "wt"
    first = worktree.create_worktree(repo, "directive/demo-y", "main", root)
    (first / "work.txt").write_text("progress so far", encoding="utf-8")
    run_git(repo, "push", "-q", "origin", "directive/demo-y")

    notes = []
    again = worktree.create_worktree(repo, "directive/demo-y", "main", root,
                                     reuse=True, note_out=notes)

    assert again == first
    assert (again / "work.txt").read_text(encoding="utf-8") == "progress so far"
    # No orphan should be created for a valid worktree
    orphan = root / "_orphans"
    assert not orphan.exists() or len(list(orphan.iterdir())) == 0


def test_dir_with_git_but_not_registered_is_moved_aside(repo, tmp_path):
    """A directory with .git file but not registered in worktree list must be moved.

    This can happen if a cleanup removed the worktree but the directory shell
    was manually recreated with just the .git file.
    """
    from tests_queue.conftest import run_git
    import shutil

    root = tmp_path / "wt"
    path = worktree.create_worktree(repo, "directive/demo-z", "main", root)
    run_git(repo, "push", "-q", "origin", "directive/demo-z")

    # Save the .git file content for re-creation
    git_content = (path / ".git").read_text(encoding="utf-8") if (path / ".git").exists() else None

    # Remove the worktree from git's registry but preserve the directory
    worktree.git(repo, "worktree", "remove", "--force", str(path))

    # Manually recreate the skeleton with .git
    path.mkdir(parents=True, exist_ok=True)
    if git_content:
        (path / ".git").write_text(git_content, encoding="utf-8")
    (path / "orphaned.txt").write_text("old content\n", encoding="utf-8")

    # Verify: .git exists but not in the worktree list
    result = worktree.git(repo, "worktree", "list", "--porcelain")
    assert "demo-z" not in result.stdout
    assert (path / ".git").exists()

    # Reuse should detect this is not a proper worktree and move it aside
    notes = []
    again = worktree.create_worktree(repo, "directive/demo-z", "main", root,
                                     reuse=True, note_out=notes)

    # A fresh worktree was created at the same path
    assert again == path
    assert (again / ".git").exists()
    # The orphaned dir was moved to _orphans
    orphan = root / "_orphans"
    assert orphan.exists()
    orphans = list(orphan.iterdir())
    assert len(orphans) == 1
    assert "demo-z" in orphans[0].name


# --- a branch already checked out in another worktree -------------------------
# 2026-10-06 (tower): a hand-created worktree carried a directive's branch, and
# the next tick's re-dispatch died on `worktree add`'s "already checked out"
# refusal - a deterministic collision with nothing to do with the work. The
# guard reads `git worktree list --porcelain` first and refuses, naming the
# occupant; a stray dir at the target path is moved aside and reported, never
# deleted.


def test_a_branch_held_by_another_worktree_refuses_cleanly(repo, tmp_path):
    """The incident shape, reuse=True: the branch is checked out elsewhere, so
    provisioning refuses with the occupying path in the error - and creates or
    moves nothing (no partial state)."""
    elsewhere = tmp_path / "hand-made"
    run_git(repo, "worktree", "add", "-q", "-b", "directive/demo-x",
            str(elsewhere), "main")

    with pytest.raises(worktree.WorktreeError, match="already checked out") as exc:
        worktree.create_worktree(repo, "directive/demo-x", "main", tmp_path / "wt",
                                 reuse=True)

    assert "hand-made" in str(exc.value)
    assert not (tmp_path / "wt").exists()      # no worktree dir, no _orphans move


def test_the_existing_branch_refusal_names_the_occupying_worktree(repo, tmp_path):
    """reuse=False already refused on the branch; now the refusal also says
    WHERE it is checked out so a human can find the hand-made worktree."""
    run_git(repo, "worktree", "add", "-q", "-b", "directive/demo-x",
            str(tmp_path / "hand-made"), "main")

    with pytest.raises(worktree.WorktreeError, match="hand-made"):
        worktree.create_worktree(repo, "directive/demo-x", "main", tmp_path / "wt")


def test_a_stray_dir_at_the_target_path_is_moved_aside_and_reported(repo, tmp_path):
    """A directory at the target path that git does not register moves to
    _orphans - never deleted - and the move is reported in the dispatch note."""
    root = tmp_path / "wt"
    stray = root / "DemoRepo--demo-x"
    stray.mkdir(parents=True)
    (stray / "leftover.txt").write_text("not a worktree\n", encoding="utf-8")

    notes = []
    path = worktree.create_worktree(repo, "directive/demo-x", "main", root,
                                    note_out=notes)

    assert path == stray and (path / ".git").exists()
    assert notes == ["moved orphaned skeleton to _orphans"]
    orphans = list((root / "_orphans").iterdir())
    assert len(orphans) == 1 and (orphans[0] / "leftover.txt").exists()


def test_a_registered_foreign_worktree_at_the_target_path_is_named_not_touched(repo, tmp_path):
    """The target dir is a live worktree for a DIFFERENT branch whose tail maps
    to the same <repo>--<tail> name - the refusal names the path and leaves it."""
    root = tmp_path / "wt"
    root.mkdir(parents=True)
    foreign = root / "DemoRepo--demo-x"
    run_git(repo, "worktree", "add", "-q", "-b", "topic/demo-x", str(foreign), "main")

    with pytest.raises(worktree.WorktreeError, match="already exists"):
        worktree.create_worktree(repo, "directive/demo-x", "main", root)

    assert (foreign / ".git").exists() and not (root / "_orphans").exists()


def test_worktree_holding_branch_names_the_holder(repo, tmp_path):
    """The porcelain seam itself: a linked worktree and the main checkout both
    count as holders; a branch nobody holds answers None."""
    from directive_queue_mcp import worktree_guard

    run_git(repo, "worktree", "add", "-q", "-b", "directive/demo-x",
            str(tmp_path / "hand-made"), "main")
    assert worktree_guard.worktree_holding_branch(
        repo, "directive/demo-x").name == "hand-made"
    assert worktree_guard.worktree_holding_branch(repo, "main").resolve() \
        == repo.resolve()
    assert worktree_guard.worktree_holding_branch(repo, "directive/nobody") is None


def test_merged_with_canonical_ignores_the_stale_mirror(repo, tmp_path):
    """canonical=<remote> narrows both the merge test and the first-parent chain
    to that remote's refs: origin's ancestor-tip evidence cannot pass work
    canonical still carries unmerged (Canonical_Remote item c)."""
    bare = tmp_path / "rfd62794" / "DemoRepo.git"
    bare.parent.mkdir(parents=True, exist_ok=True)
    run_git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    run_git(repo, "remote", "add", "upstream", str(bare))
    run_git(repo, "push", "-q", "upstream", "main")
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "w.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "w.txt")
    run_git(repo, "commit", "-q", "-m", "v1")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge early tip", "directive/demo")
    run_git(repo, "push", "-q", "origin", "main")
    run_git(repo, "push", "-q", "origin", "directive/demo")      # mirror's copy: v1
    run_git(repo, "checkout", "-q", "directive/demo")
    (repo / "w2.txt").write_text("y\n", encoding="utf-8")
    run_git(repo, "add", "w2.txt")
    run_git(repo, "commit", "-q", "-m", "v2")
    run_git(repo, "push", "-q", "upstream", "directive/demo")    # canonical: v2, unmerged
    run_git(repo, "checkout", "-q", "main")
    assert worktree.merged(repo, "directive/demo", "main")                       # the stale read
    assert not worktree.merged(repo, "directive/demo", "main", canonical="upstream")


def test_merged_resolves_the_branch_tip_via_the_remote_ref_when_no_local_head_exists(repo):
    """A checkout with no local head for the branch - only refs/remotes/origin/<b>
    is left - must still measure real work against the Base commit row.
    2026-09-26, RFD_Memory_MCP MemoryCountDiscrepancy: no local branch,
    refs/remotes/origin/<b> at a tip 3 commits past base, refused as 'no
    commits of its own' because this used to rev-list against the bare,
    unresolvable local name instead of the remote-tracking ref."""
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "w.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "w.txt")
    run_git(repo, "commit", "-q", "-m", "real work")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge demo", "directive/demo")
    run_git(repo, "push", "-q", "origin", "main")
    run_git(repo, "push", "-q", "origin", "directive/demo")
    run_git(repo, "branch", "-q", "-D", "directive/demo")   # only the remote-tracking ref is left
    assert worktree.merged(repo, "directive/demo", "main", base)

