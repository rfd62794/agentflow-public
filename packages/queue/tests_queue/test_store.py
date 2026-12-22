import os
import subprocess

import pytest

from directive_queue_mcp import config
from directive_queue_mcp import queue_block as qb
from directive_queue_mcp import relay
from directive_queue_mcp import store
from tests_queue.conftest import run_git

NOW = "2026-09-19 14:02"


def write_directive(repo, text, name="Phase_1_Directive.md"):
    path = repo / "docs" / "directives" / name
    path.write_bytes(text.encode("utf-8"))
    return path


def capture_announce(monkeypatch):
    sent = []
    monkeypatch.setattr(relay, "announce",
                        lambda kind, payload, **kw: sent.append((kind, payload)) or {})
    return sent


def test_git_children_never_inherit_the_lanes_venv(tmp_path, monkeypatch):
    """store.git drives commit/rebase/push on target repos - hooks fire.
    Under `uv run agentflow` the install's VIRTUAL_ENV and .venv PATH entry
    must not reach them (the 2026-10-12 Svc_Dashboard leak)."""
    foreign = tmp_path / "lane" / ".venv"
    scripts = foreign / ("Scripts" if os.name == "nt" else "bin")
    monkeypatch.setenv("VIRTUAL_ENV", str(foreign))
    monkeypatch.setenv("PATH", os.pathsep.join([str(scripts), os.environ["PATH"]]))
    seen = {}

    class FakePopen:
        def __init__(self, argv, **kw):
            seen["env"] = kw.get("env")
            self.pid = 0
            self.returncode = 0
            self.args = argv

        def communicate(self, timeout=None):
            return "", ""

    monkeypatch.setattr(store.subprocess, "Popen", FakePopen)
    store.git(tmp_path, "status")
    env = seen["env"]
    assert env["GIT_TERMINAL_PROMPT"] == "0"    # the noninteractive vars stay
    assert "VIRTUAL_ENV" not in env
    assert str(scripts) not in env["PATH"].split(os.pathsep)


def test_first_write_appends_block(repo):
    path = write_directive(repo, "# Phase 1\n\nBody.\n")
    state = store.update_status(path, repo, "Queued", None, "robert-claude", assigned_to="claude", now=NOW)
    assert state.status == "Queued"
    assert path.read_text(encoding="utf-8").startswith("# Phase 1\n\nBody.\n\n<!-- queue:start -->")


def test_optimistic_conflict_does_not_write(repo):
    path = write_directive(repo, "# Phase 1\n")
    before = path.read_bytes()
    with pytest.raises(store.StoreError, match="status changed since you read it: now none"):
        store.update_status(path, repo, "Approved", "Queued", "robert-claude", now=NOW)
    assert path.read_bytes() == before


def test_same_status_update_with_a_changed_assignee_succeeds(repo):
    path = write_directive(repo, "# Phase 1\n\n" + qb.render(
        qb.QueueState("Queued", "devin-tower")) + "\n")
    state = store.update_status(path, repo, "Queued", "Queued", "robert-claude",
                                assigned_to="devin", now=NOW)
    assert state.status == "Queued"
    assert state.assigned_to == "devin"
    assert "assignee devin-tower -> devin" in state.log[-1]


def test_crlf_file_stays_crlf_outside_block(repo):
    path = write_directive(repo, "# Phase 1\r\n\r\nBody line.\r\n")
    store.update_status(path, repo, "Queued", None, "robert-claude", now=NOW)
    raw = path.read_bytes().decode("utf-8")
    assert raw.startswith("# Phase 1\r\n\r\nBody line.\r\n")
    assert "\n" not in raw.replace("\r\n", "")


def test_rule_violation_becomes_store_error(repo):
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState("Queued")) + "\n")
    with pytest.raises(store.StoreError, match="Robert's call"):
        store.update_status(path, repo, "Approved", "Queued", "devin", now=NOW)


def test_a_pathological_block_span_refuses_naming_the_file_and_leaves_it_untouched(repo):
    """2026-09-27 safety net: a located block that spans real document structure (here,
    the marker text sitting alone on its own line inside a fenced code example, which
    block_pattern's anchor alone does not rule out) is refused rather than written — the
    error names the file, and the file on disk is byte-for-byte unchanged."""
    text = (
        "# Directive\n\n## Repro\n\n```\n<!-- queue:start -->\n```\n\n"
        "## Findings\n\nSomething important lives here.\n\n"
        + qb.render(qb.QueueState("Queued")) + "\n"
    )
    path = write_directive(repo, text)
    before = path.read_bytes()
    with pytest.raises(store.StoreError, match=r"Phase_1_Directive\.md.*heading lines"):
        store.update_status(path, repo, "Approved", "Queued", "robert-claude", now=NOW)
    assert path.read_bytes() == before


def test_review_requires_branch_with_commits(repo):
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState("In progress", "claude", "directive/demo")) + "\n")
    with pytest.raises(store.StoreError, match="does not exist"):
        store.update_status(path, repo, "Review", "In progress", "claude-dispatched", now=NOW)
    run_git(repo, "branch", "directive/demo")
    with pytest.raises(store.StoreError, match="no commits beyond main"):
        store.update_status(path, repo, "Review", "In progress", "claude-dispatched", now=NOW)
    run_git(repo, "checkout", "-q", "directive/demo")
    (repo / "work.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "work.txt")
    run_git(repo, "commit", "-q", "-m", "work")
    run_git(repo, "checkout", "-q", "main")
    # Local commits alone are not enough: Review claims work exists to review,
    # and work only survives a cleaned-up worktree when the remote carries it.
    run_git(repo, "push", "-q", "origin", "directive/demo")
    state = store.update_status(path, repo, "Review", "In progress", "claude-dispatched", now=NOW)
    assert state.status == "Review"


def test_review_refuses_a_branch_the_remote_never_saw(repo):
    """The 2026-09-22 hole: three runs wrote In progress -> Review and died with
    their commits unpushed; the worktrees were cleaned and two lost the work
    entirely. A Review claim the remote cannot back is refused, and the
    directive stays In progress where supervision can still see the run."""
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState("In progress", "claude", "directive/demo")) + "\n")
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "work.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "work.txt")
    run_git(repo, "commit", "-q", "-m", "work")
    run_git(repo, "checkout", "-q", "main")
    with pytest.raises(store.StoreError, match="has no commits on the remote — push it first"):
        store.update_status(path, repo, "Review", "In progress", "claude-dispatched", now=NOW)
    assert store.read_state(path).status == "In progress"


def test_review_refuses_a_remote_branch_without_commits_past_the_base_commit(repo):
    """The branch was pushed once but the work stayed local: the remote ref
    exists yet its tip is still the dispatch-time Base commit — nothing was
    uploaded to review. commits_beyond is remote-first (2026-09-25): the
    remote's tip, not the local ref with its unpushed commit, is what the
    first evidence check measures, so it is the one that catches this now —
    the local ref is never consulted at all."""
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    run_git(repo, "push", "-q", "origin", "directive/demo")     # remote tip == base
    (repo / "work.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "work.txt")
    run_git(repo, "commit", "-q", "-m", "work")                 # never pushed
    run_git(repo, "checkout", "-q", "main")
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState(
        "In progress", "claude", "directive/demo", "main", base_commit=base)) + "\n")
    with pytest.raises(store.StoreError, match="has no commits beyond main"):
        store.update_status(path, repo, "Review", "In progress", "claude-dispatched", now=NOW)
    assert store.read_state(path).status == "In progress"


def test_review_refuses_when_the_remote_cannot_be_queried(repo):
    """Offline honesty, mirroring the claim check's posture: a Review claim that
    cannot be verified does not get written — refuse, never silently pass."""
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState("In progress", "claude", "directive/demo")) + "\n")
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "work.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "work.txt")
    run_git(repo, "commit", "-q", "-m", "work")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "remote", "remove", "origin")
    with pytest.raises(store.StoreError, match="cannot verify branch directive/demo"):
        store.update_status(path, repo, "Review", "In progress", "claude-dispatched", now=NOW)
    assert store.read_state(path).status == "In progress"


def test_review_without_a_branch_is_refused(repo):
    """Review needs a Branch per the tool docs and check_transition — a block
    with no branch never reaches the git checks at all."""
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState("In progress", "claude")) + "\n")
    with pytest.raises(store.StoreError, match="Review needs a Branch"):
        store.update_status(path, repo, "Review", "In progress", "claude-dispatched", now=NOW)
    assert store.read_state(path).status == "In progress"


# --- remote-only branches and the merged-branch row move -----------------------


def test_branch_exists_finds_a_remote_only_branch(repo):
    run_git(repo, "checkout", "-q", "-b", "directive/remote-only")
    (repo / "work.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "work.txt")
    run_git(repo, "commit", "-q", "-m", "work")
    run_git(repo, "push", "-q", "origin", "directive/remote-only")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "branch", "-q", "-D", "directive/remote-only")
    assert store.branch_exists(repo, "directive/remote-only")


def test_branch_exists_still_refuses_a_branch_that_exists_nowhere(repo):
    assert not store.branch_exists(repo, "directive/never-existed")


def merged_branch(repo, name="directive/merged"):
    """A branch with commits that are merged into main and pushed to origin."""
    run_git(repo, "checkout", "-q", "-b", name)
    (repo / "work.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "work.txt")
    run_git(repo, "commit", "-q", "-m", "work")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", name, "-m", f"merge {name}")
    run_git(repo, "push", "-q", "origin", "main")
    return name


def test_a_review_row_moves_its_branch_to_an_already_merged_one(repo):
    """The rebuilt-work bookkeeping write: the row stays in Review, only the
    Branch cell moves, and the note says why the usual evidence is absent."""
    branch = merged_branch(repo)
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState(
        "Review", "devin", "directive/dead", "main")) + "\n")
    state = store.update_status(path, repo, "Review", "Review", "devin",
                                branch=branch, now=NOW)
    assert state.branch == branch
    assert f"branch -> {branch} (merged)" in state.log[-1]


def test_a_blocked_row_moves_its_branch_to_an_already_merged_one(repo):
    branch = merged_branch(repo)
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState(
        "Blocked", "devin", "directive/dead", "main")) + "\n")
    state = store.update_status(path, repo, "Blocked", "Blocked", "devin",
                                branch=branch, note="run died", now=NOW)
    assert state.branch == branch
    assert f"branch -> {branch} (merged)" in state.log[-1]


def test_a_review_row_cannot_move_to_an_unmerged_branch(repo):
    run_git(repo, "checkout", "-q", "-b", "directive/unmerged")
    (repo / "work.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "work.txt")
    run_git(repo, "commit", "-q", "-m", "work")
    run_git(repo, "checkout", "-q", "main")
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState(
        "Review", "devin", "directive/dead", "main")) + "\n")
    with pytest.raises(store.StoreError, match="is not merged into main"):
        store.update_status(path, repo, "Review", "Review", "devin",
                            branch="directive/unmerged", now=NOW)
    assert store.read_state(path).branch == "directive/dead"


# --- work finished outside a dispatch: Queued/Draft -> Review, -> Done --------


def test_queued_to_review_records_finished_outside_a_dispatch(repo):
    """A branch pushed by hand, outside any dispatch, while its row still said
    Queued — 2026-09-25's problem #1. Same evidence as In progress -> Review
    (commits_beyond / branch_exists / remote_review_tip), plus the note."""
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "work.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "work.txt")
    run_git(repo, "commit", "-q", "-m", "work")
    run_git(repo, "push", "-q", "origin", "directive/demo")
    run_git(repo, "checkout", "-q", "main")
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState(
        "Queued", "claude", "directive/demo")) + "\n")
    state = store.update_status(path, repo, "Review", "Queued", "robert-claude", now=NOW)
    assert state.status == "Review"
    assert "finished outside a dispatch" in state.log[-1]


def test_draft_to_review_records_finished_outside_a_dispatch(repo):
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "work.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "work.txt")
    run_git(repo, "commit", "-q", "-m", "work")
    run_git(repo, "push", "-q", "origin", "directive/demo")
    run_git(repo, "checkout", "-q", "main")
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState(
        "Draft", "claude", "directive/demo")) + "\n")
    state = store.update_status(path, repo, "Review", "Draft", "robert-claude", now=NOW)
    assert state.status == "Review"
    assert "finished outside a dispatch" in state.log[-1]


def test_queued_to_review_still_refuses_without_commits(repo):
    run_git(repo, "branch", "directive/demo")   # no commits beyond main
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState(
        "Queued", "claude", "directive/demo")) + "\n")
    with pytest.raises(store.StoreError, match="no commits beyond main"):
        store.update_status(path, repo, "Review", "Queued", "robert-claude", now=NOW)


def test_queued_to_review_still_refuses_a_branch_the_remote_never_saw(repo):
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "work.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "work.txt")
    run_git(repo, "commit", "-q", "-m", "work")
    run_git(repo, "checkout", "-q", "main")
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState(
        "Queued", "claude", "directive/demo")) + "\n")
    with pytest.raises(store.StoreError, match="has no commits on the remote — push it first"):
        store.update_status(path, repo, "Review", "Queued", "robert-claude", now=NOW)


def test_queued_row_marked_done_on_a_merged_branch(repo):
    """2026-09-25's problem #2: a Queued row whose branch was already merged
    had no path to Done — mark_done only ever accepted Review/Blocked."""
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "work.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "work.txt")
    run_git(repo, "commit", "-q", "-m", "work")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-edit", "directive/demo")
    run_git(repo, "push", "-q", "origin", "main")
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState(
        "Queued", "claude", "directive/demo")) + "\n")
    state = store.update_status(path, repo, "Done", "Queued", "robert-claude",
                                note="done: merged outside a dispatch", now=NOW)
    assert state.status == "Done"


def test_draft_row_cannot_be_marked_done_on_an_unmerged_branch(repo):
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "work.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "work.txt")
    run_git(repo, "commit", "-q", "-m", "work")
    run_git(repo, "checkout", "-q", "main")
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState(
        "Draft", "claude", "directive/demo")) + "\n")
    with pytest.raises(store.StoreError, match="not merged into main"):
        store.update_status(path, repo, "Done", "Draft", "robert-claude", now=NOW)


# --- remote-first branch resolution (commits_beyond / branch_exists / is_merged) --


def test_commits_beyond_prefers_a_remote_tip_over_a_stale_local_ref(repo):
    """2026-09-25's problem #4: the review/done check judged the branch by a
    stale LOCAL ref (an ancestor of main) while the remote already held a tip
    well past it, and reported "no commits beyond main". The remote wins."""
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "work.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "work.txt")
    run_git(repo, "commit", "-q", "-m", "work")
    run_git(repo, "push", "-q", "origin", "directive/demo")   # remote holds the commit
    run_git(repo, "reset", "-q", "--hard", "main")             # local rewinds to an ancestor of main
    run_git(repo, "checkout", "-q", "main")
    assert store.commits_beyond(repo, "directive/demo", "main") == 1
    assert store.branch_exists(repo, "directive/demo")


def test_resolved_branch_ref_falls_back_to_the_local_ref(repo):
    run_git(repo, "checkout", "-q", "-b", "directive/local-only")
    (repo / "work.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "work.txt")
    run_git(repo, "commit", "-q", "-m", "work")
    run_git(repo, "checkout", "-q", "main")
    assert store.resolved_branch_ref(repo, "directive/local-only") == "directive/local-only"
    assert store.commits_beyond(repo, "directive/local-only", "main") == 1


def test_review_measures_canonical_when_the_mirrors_ref_is_stale(repo, tmp_path):
    """2026-09-26's Tower failure: origin/<branch> (the fork's
    ref) sat at the branch's base commit while canonical already held the
    published tip - the -> Review write's commits-beyond check measured the
    stale mirror first and refused "no commits beyond main" on work that was
    in fact pushed. The copy of record's ref is the evidence."""
    _canonical(repo, tmp_path)
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "work.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "work.txt")
    run_git(repo, "commit", "-q", "-m", "work")
    run_git(repo, "push", "-q", "upstream", "directive/demo")  # canonical: the real tip
    run_git(repo, "checkout", "-q", "main")
    # The mirror's copy of the branch is just the base commit - pushed before
    # the work existed, exactly the shape the dispatch worktree setup leaves.
    run_git(repo, "push", "-q", "origin", "main:refs/heads/directive/demo")
    run_git(repo, "fetch", "-q", "origin")
    run_git(repo, "fetch", "-q", "upstream")
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState(
        "In progress", "claude", "directive/demo")) + "\n")
    state = store.update_status(path, repo, "Review", "In progress",
                                "claude-dispatched", now=NOW)
    assert state.status == "Review"


def test_review_accepts_a_branch_whose_local_ref_is_stale(repo):
    """The Review evidence check itself (not just the raw helper) must see the
    remote's commits, not the stale local ref."""
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState(
        "In progress", "claude", "directive/demo")) + "\n")
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "work.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "work.txt")
    run_git(repo, "commit", "-q", "-m", "work")
    run_git(repo, "push", "-q", "origin", "directive/demo")
    run_git(repo, "reset", "-q", "--hard", "main")
    run_git(repo, "checkout", "-q", "main")
    state = store.update_status(path, repo, "Review", "In progress", "claude-dispatched", now=NOW)
    assert state.status == "Review"


# --- generalised same-status Branch correction (any status) -------------------


def test_a_draft_row_corrects_its_branch_to_one_pushed_to_a_remote(repo):
    """2026-09-25's problem #3: the recorded Branch pointed at an empty branch
    while the real work sat on a differently named one, and nothing but an
    allowed status move with a branch argument could fix it — for ANY status,
    not just Review/Blocked, and without needing the branch to be merged."""
    run_git(repo, "checkout", "-q", "-b", "directive/real-work")
    (repo / "work.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "work.txt")
    run_git(repo, "commit", "-q", "-m", "work")
    run_git(repo, "push", "-q", "origin", "directive/real-work")
    run_git(repo, "checkout", "-q", "main")
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState(
        "Draft", "claude", "directive/empty")) + "\n")
    state = store.update_status(path, repo, "Draft", "Draft", "robert-claude",
                                branch="directive/real-work", now=NOW)
    assert state.branch == "directive/real-work"
    assert "branch -> directive/real-work (corrected)" in state.log[-1]


def test_a_draft_row_cannot_correct_to_a_branch_no_remote_carries(repo):
    run_git(repo, "checkout", "-q", "-b", "directive/local-only")
    (repo / "work.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "work.txt")
    run_git(repo, "commit", "-q", "-m", "work")
    run_git(repo, "checkout", "-q", "main")
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState(
        "Draft", "claude", "directive/empty")) + "\n")
    with pytest.raises(store.StoreError, match="does not exist on any remote"):
        store.update_status(path, repo, "Draft", "Draft", "robert-claude",
                            branch="directive/local-only", now=NOW)
    assert store.read_state(path).branch == "directive/empty"


def test_update_status_writes_a_depends_on_row(repo):
    """The store half of the prose-backfill path: a caller that passes
    depends_on gets it written; a caller that does not carries the row forward."""
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState("Draft", "devin")) + "\n")
    state = store.update_status(path, repo, "Queued", "Draft", "robert-claude",
                                depends_on=["A_Directive.md"], now=NOW)
    assert state.depends_on == ["A_Directive.md"]
    carried = store.update_status(path, repo, "Approved", "Queued", "robert-claude", now=NOW)
    assert carried.depends_on == ["A_Directive.md"]


def test_done_requires_merge(repo):
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "work.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "work.txt")
    run_git(repo, "commit", "-q", "-m", "work")
    run_git(repo, "checkout", "-q", "main")
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState("Review", "claude", "directive/demo")) + "\n")
    with pytest.raises(store.StoreError, match="not merged into main"):
        store.update_status(path, repo, "Done", "Review", "robert-claude", now=NOW)
    run_git(repo, "merge", "-q", "--no-edit", "directive/demo")
    run_git(repo, "push", "-q", "origin", "main")   # the remote-tracking ref is the measure
    assert store.update_status(path, repo, "Done", "Review", "robert-claude", now=NOW).status == "Done"


def test_done_on_a_deleted_but_merged_branch(repo):
    """Merged branches get deleted after the PR lands; the 2026-09-22 sweep found
    three Review directives that could not be marked Done because "branch missing"
    read as "not merged". The proof is the recorded Head commit, not the merge
    commit's message - a message naming the branch is text, and the --grep
    fallback that trusted it is gone (2026-10-03)."""
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "work.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "work.txt")
    run_git(repo, "commit", "-q", "-m", "work")
    head = run_git(repo, "rev-parse", "directive/demo").strip()
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "Merge branch 'directive/demo'", "directive/demo")
    run_git(repo, "push", "-q", "origin", "main")
    run_git(repo, "branch", "-q", "-D", "directive/demo")
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState(
        "Review", "claude", "directive/demo", head_commit=head)) + "\n")
    state = store.update_status(path, repo, "Done", "Review", "robert-claude", now=NOW)
    assert state.status == "Done"


def test_done_on_a_deleted_branch_merged_via_a_remote_tracking_ref(repo):
    """The cross-remote merge shape: laptop merges its branch into
    upstream/main, Tower syncs it to origin/main, and the merge commit names
    'upstream/main' — never the directive branch. The local ref is deleted,
    but origin/<branch> still carries the tip and is the proof."""
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "work.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "work.txt")
    run_git(repo, "commit", "-q", "-m", "work")
    run_git(repo, "push", "-q", "origin", "directive/demo")   # origin/<branch> carries the tip
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m",
            "Merge remote-tracking branch 'upstream/main'", "directive/demo")
    run_git(repo, "push", "-q", "origin", "main")
    run_git(repo, "branch", "-q", "-D", "directive/demo")
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState("Review", "claude", "directive/demo")) + "\n")
    state = store.update_status(path, repo, "Done", "Review", "robert-claude", now=NOW)
    assert state.status == "Done"


def test_done_on_a_deleted_branch_with_an_unmerged_remote_ref_is_refused(repo):
    """A remote-tracking ref that was never merged is not proof either —
    same shape, no merge into the base, same refusal."""
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "work.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "work.txt")
    run_git(repo, "commit", "-q", "-m", "work")
    run_git(repo, "push", "-q", "origin", "directive/demo")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "branch", "-q", "-D", "directive/demo")
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState("Review", "claude", "directive/demo")) + "\n")
    with pytest.raises(store.StoreError, match="not merged into main"):
        store.update_status(path, repo, "Done", "Review", "robert-claude", now=NOW)


def test_done_on_a_deleted_never_merged_branch_is_refused(repo):
    """A deleted ref is not proof of a merge: with no merge commit naming the
    branch in main's history, the same refusal stands."""
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "work.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "work.txt")
    run_git(repo, "commit", "-q", "-m", "work")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "branch", "-q", "-D", "directive/demo")
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState("Review", "claude", "directive/demo")) + "\n")
    with pytest.raises(store.StoreError, match="not merged into main"):
        store.update_status(path, repo, "Done", "Review", "robert-claude", now=NOW)


def test_done_from_blocked_with_a_merged_branch(repo):
    """Blocked -> Done exists for work that merged while its row said Blocked."""
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "work.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "work.txt")
    run_git(repo, "commit", "-q", "-m", "work")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-edit", "directive/demo")
    run_git(repo, "push", "-q", "origin", "main")
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState("Blocked", "claude", "directive/demo")) + "\n")
    assert store.update_status(path, repo, "Done", "Blocked", "robert-claude", now=NOW).status == "Done"


def test_done_from_blocked_still_refuses_an_unmerged_branch(repo):
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "work.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "work.txt")
    run_git(repo, "commit", "-q", "-m", "work")
    run_git(repo, "checkout", "-q", "main")
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState("Blocked", "claude", "directive/demo")) + "\n")
    with pytest.raises(store.StoreError, match="not merged into main"):
        store.update_status(path, repo, "Done", "Blocked", "robert-claude", now=NOW)


def test_done_on_a_branchless_row_uses_the_note_as_evidence(repo):
    """A row whose queue block names no Branch — a direction questionnaire whose
    DIRECTION.md is answered on the base branch, an audit whose report is
    committed there — has nothing for the merge check to measure. The evidence
    note is the proof, the same shape the In progress -> Done edge takes for
    work Robert merged by hand."""
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState("Review", "claude")) + "\n")
    state = store.update_status(path, repo, "Done", "Review", "robert-claude",
                                note="done: DIRECTION.md answers committed on main", now=NOW)
    assert state.status == "Done"


def test_done_on_a_branchless_row_without_a_note_is_refused(repo):
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState("Blocked", "claude")) + "\n")
    with pytest.raises(store.StoreError, match="no branch for the merge check"):
        store.update_status(path, repo, "Done", "Blocked", "robert-claude", now=NOW)
    assert store.read_state(path).status == "Blocked"


def test_done_honours_the_directives_base_branch(repo):
    """The queue block's Base branch row is the merge target: work merged into
    dev writes Done even though main never carried it (the ExampleMCP case)."""
    run_git(repo, "checkout", "-q", "-b", "dev")
    (repo / "dev.txt").write_text("dev\n", encoding="utf-8")
    run_git(repo, "add", "dev.txt")
    run_git(repo, "commit", "-q", "-m", "dev")
    run_git(repo, "push", "-q", "-u", "origin", "dev")
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "work.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "work.txt")
    run_git(repo, "commit", "-q", "-m", "work")
    run_git(repo, "checkout", "-q", "dev")
    run_git(repo, "merge", "-q", "--no-edit", "directive/demo")
    run_git(repo, "push", "-q", "origin", "dev")
    run_git(repo, "checkout", "-q", "main")
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState(
        "Review", "claude", "directive/demo", "dev")) + "\n")
    state = store.update_status(path, repo, "Done", "Review", "robert-claude", now=NOW)
    assert state.status == "Done"


def test_done_with_a_merged_base_accepts_work_merged_into_main(repo):
    run_git(repo, "checkout", "-q", "-b", "stacked-base")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "work.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "work.txt")
    run_git(repo, "commit", "-q", "-m", "work")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge demo", "directive/demo")
    run_git(repo, "push", "-q", "origin", "main")
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState(
        "Review", "claude", "directive/demo", "stacked-base")) + "\n")
    assert store.update_status(
        path, repo, "Done", "Review", "robert-claude", now=NOW).status == "Done"


def test_done_with_a_merged_base_refuses_work_not_merged_into_main(repo):
    run_git(repo, "checkout", "-q", "-b", "stacked-base")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "work.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "work.txt")
    run_git(repo, "commit", "-q", "-m", "work")
    run_git(repo, "checkout", "-q", "main")
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState(
        "Review", "claude", "directive/demo", "stacked-base")) + "\n")
    with pytest.raises(store.StoreError, match="not merged into main"):
        store.update_status(path, repo, "Done", "Review", "robert-claude", now=NOW)


def test_done_with_a_base_branch_refuses_a_default_branch_only_merge(repo):
    """Base branch is the target, not 'merged somewhere': merged into main but
    not into the declared dev base still refuses."""
    run_git(repo, "checkout", "-q", "-b", "dev")
    (repo / "dev.txt").write_text("dev\n", encoding="utf-8")
    run_git(repo, "add", "dev.txt")
    run_git(repo, "commit", "-q", "-m", "dev")
    run_git(repo, "push", "-q", "-u", "origin", "dev")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "work.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "work.txt")
    run_git(repo, "commit", "-q", "-m", "work")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-edit", "directive/demo")
    run_git(repo, "push", "-q", "origin", "main")
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState(
        "Review", "claude", "directive/demo", "dev")) + "\n")
    with pytest.raises(store.StoreError, match="not merged into dev"):
        store.update_status(path, repo, "Done", "Review", "robert-claude", now=NOW)


def test_done_resolves_via_the_remote_tracking_ref(repo):
    """A checkout behind its remote: the merge is on origin/main while local
    main never saw it — the remote-tracking ref is the measure."""
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "work.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "work.txt")
    run_git(repo, "commit", "-q", "-m", "work")
    run_git(repo, "checkout", "-q", "main")
    before = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "merge", "-q", "--no-edit", "directive/demo")
    run_git(repo, "push", "-q", "origin", "main")
    # The local ref rewinds to before the merge; the tracking ref keeps it.
    run_git(repo, "reset", "-q", "--hard", before)
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState(
        "Review", "claude", "directive/demo")) + "\n")
    state = store.update_status(path, repo, "Done", "Review", "robert-claude", now=NOW)
    assert state.status == "Done"


def test_done_falls_back_to_the_local_ref_and_the_refusal_says_so(repo):
    """A target no remote carries (dev was never pushed): the local ref is the
    measure, and a refusal names the fallback rather than silently using it."""
    run_git(repo, "checkout", "-q", "-b", "dev")
    (repo / "dev.txt").write_text("dev\n", encoding="utf-8")
    run_git(repo, "add", "dev.txt")
    run_git(repo, "commit", "-q", "-m", "dev")
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "work.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "work.txt")
    run_git(repo, "commit", "-q", "-m", "work")
    run_git(repo, "checkout", "-q", "dev")
    run_git(repo, "checkout", "-q", "main")
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState(
        "Review", "claude", "directive/demo", "dev")) + "\n")
    with pytest.raises(store.StoreError, match="no remote-tracking ref"):
        store.update_status(path, repo, "Done", "Review", "robert-claude", now=NOW)
    run_git(repo, "checkout", "-q", "dev")
    run_git(repo, "merge", "-q", "--no-edit", "directive/demo")
    run_git(repo, "checkout", "-q", "main")
    state = store.update_status(path, repo, "Done", "Review", "robert-claude", now=NOW)
    assert state.status == "Done"


def test_the_tick_auto_retry_pair_of_edges(repo):
    """Blocked -> Queued -> Approved is the one self-driven path the tick may take,
    and only with the auto-retry marker on the note."""
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState("Blocked", "devin", "directive/demo")) + "\n")
    note = "auto-retry 1/1: run pid 12 is gone and the directive never moved"
    with pytest.raises(store.StoreError, match="Robert's call"):
        store.update_status(path, repo, "Queued", "Blocked", "agentflow-tick",
                            note="retry it", now=NOW)
    state = store.update_status(path, repo, "Queued", "Blocked", "agentflow-tick",
                                note=note, now=NOW)
    assert state.status == "Queued"
    state = store.update_status(path, repo, "Approved", "Queued", "agentflow-tick",
                                note=note, now=NOW)
    assert state.status == "Approved"


def test_the_tick_cannot_approve_a_directive_it_did_not_requeue(repo):
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState("Queued", "devin")) + "\n")
    with pytest.raises(store.StoreError, match="Robert's call"):
        store.update_status(path, repo, "Approved", "Queued", "agentflow-tick",
                            note="auto-retry 1/1: run pid 12 is gone", now=NOW)


def test_legacy_close_skips_merge_check(repo):
    path = write_directive(repo, "# Old phase\n")
    state = store.update_status(path, repo, "Done", None, "robert-claude", note="legacy: done in abc123", now=NOW)
    assert state.status == "Done"


def test_default_branch_falls_back_to_current(repo):
    assert store.default_branch(repo) == "main"


def test_read_state_empty_without_block(repo):
    path = write_directive(repo, "# P\n")
    assert store.read_state(path) == qb.QueueState()


def test_read_state_on_a_stray_non_utf8_byte_names_the_file(repo):
    """A bare UnicodeDecodeError names a byte position, not a file - and used to
    crash mark_done for every directive in the repo the moment _open_children's
    scan reached one bad file (2026-09-25). StoreError must name the path."""
    path = repo / "docs" / "directives" / "Bad_Directive.md"
    path.write_bytes(b"# P\n\n<!-- queue:start -->\n\xff\n<!-- queue:end -->\n")
    with pytest.raises(store.StoreError) as exc:
        store.read_state(path)
    assert str(path) in str(exc.value)


def test_illegal_transition_reported_before_git_checks(repo):
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState("Blocked")) + "\n")
    with pytest.raises(store.StoreError, match="cannot move"):
        store.update_status(path, repo, "In progress", "Blocked", "robert-claude", now=NOW)


def test_race_between_read_and_write_uses_spec_message(repo, monkeypatch):
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState("Queued")) + "\n")

    call_count = [0]
    original_read = store._read

    def mock_read(p):
        call_count[0] += 1
        if call_count[0] == 1:  # First call (initial read) returns original
            return original_read(p)
        # Second call (race check) returns modified version
        raw = p.read_bytes().decode("utf-8")
        modified = raw.replace("| Queued |", "| Approved |")
        return modified.replace("\r\n", "\n"), "\n"

    monkeypatch.setattr(store, "_read", mock_read)

    before = path.read_bytes()
    with pytest.raises(store.StoreError, match="status changed since you read it: now Approved"):
        store.update_status(path, repo, "Approved", "Queued", "robert-claude", now=NOW)
    assert path.read_bytes() == before


def test_replace_failure_cleans_up_temp_file_and_raises_store_error(repo, monkeypatch):
    path = write_directive(repo, "# P\n")
    before = path.read_bytes()

    def bad_replace(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(store.os, "replace", bad_replace)
    with pytest.raises(store.StoreError, match="could not write"):
        store.update_status(path, repo, "Queued", None, "robert-claude", now=NOW)
    assert path.read_bytes() == before
    assert list(path.parent.glob(".dq-*.tmp")) == []


def test_default_branch_prefers_main_over_current_feature_branch(repo):
    run_git(repo, "checkout", "-q", "-b", "feature/x")
    assert store.default_branch(repo) == "main"


def _policy_directive(repo, kind="untested-module", status="Queued"):
    block = qb.render(qb.QueueState(status, "devin", None, None, (), kind))
    return write_directive(repo, "# Auto\n\n" + block + "\n", name="Auto_thing.md")


def test_policy_approval_survives_the_store_preflight(repo):
    """update_status validates twice - once in its own pre-flight, once inside qb.apply -
    and the pre-flight originally dropped `policy`, so every policy-approved dispatch
    failed with "Queued -> Approved is Robert's call" from a check two frames too early.

    The queue_block unit tests passed throughout, because they call qb.apply directly.
    This test sits at the layer where the duplicated validation actually lives.
    """
    path = _policy_directive(repo)
    state = store.update_status(path, repo, "Approved", "Queued", qb.POLICY_ACTOR,
                                assigned_to="devin", now=NOW)
    assert state.status == "Approved"
    assert state.policy == "untested-module"


def test_store_still_refuses_a_policy_actor_without_a_row(repo):
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState("Queued", "devin")) + "\n",
                           name="Hand_written.md")
    with pytest.raises(store.StoreError, match="Robert's call"):
        store.update_status(path, repo, "Approved", "Queued", qb.POLICY_ACTOR,
                            assigned_to="devin", now=NOW)


def test_store_still_refuses_policy_actor_marking_done(repo):
    path = _policy_directive(repo, status="Review")
    with pytest.raises(store.StoreError, match="Robert's call"):
        store.update_status(path, repo, "Done", "Review", qb.POLICY_ACTOR, now=NOW)


def test_a_status_commit_is_pushed_to_every_remote(repo, monkeypatch, tmp_path):
    """Closing the claim window (2026-09-23): a queue write used to stay local
    until some unrelated push, so a peer's fetch-at-claim could not see an
    approval for minutes — that is how the laptop and Tower both dispatched
    Bookkeeping_Push_Sweep. The status commit now goes to every configured
    remote immediately; fork topology means the peer reads a different remote
    than the writer pushes."""
    monkeypatch.setattr(config, "commit_status_enabled", lambda env=None: True)
    bare2 = tmp_path / "upstream.git"
    run_git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare2))
    run_git(repo, "remote", "add", "upstream", str(bare2))
    path = write_directive(repo, "# P\n")
    store.update_status(path, repo, "Queued", None, "robert-claude", now=NOW)
    head = run_git(repo, "rev-parse", "HEAD").strip()
    assert head != run_git(repo, "rev-parse", "HEAD~1").strip()  # committed
    for remote in ("origin", "upstream"):
        assert run_git(repo, "ls-remote", remote, "main").split()[0] == head


def test_a_failed_push_still_returns_the_status_write(repo, monkeypatch):
    """Push is best-effort: a dead remote must not roll back the local queue
    write or the commit — the bookkeeping sweep reconciles later."""
    monkeypatch.setattr(config, "commit_status_enabled", lambda env=None: True)
    run_git(repo, "remote", "set-url", "origin", str(repo.parent / "gone.git"))
    path = write_directive(repo, "# P\n")
    state = store.update_status(path, repo, "Queued", None, "robert-claude", now=NOW)
    assert state.status == "Queued"
    assert store.read_state(path).status == "Queued"
    assert run_git(repo, "log", "-1", "--format=%s").strip().startswith("Queue:")


# ---- every configured remote (Multi_Remote_Checks_Directive) ------------------------------

def _upstream(repo, tmp_path, monkeypatch, table=False, also=()):
    """A second bare remote, `upstream`, configured the way an install configures it."""
    bare = tmp_path / "upstream.git"
    run_git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    run_git(repo, "remote", "add", "upstream", str(bare))
    run_git(repo, "push", "-q", "upstream", "main")
    entry = f'{{url = "{bare.as_posix()}", gh_user = "x"}}' if table else f'"{bare.as_posix()}"'
    extra = "".join(f', "{u}"' for u in also)
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f"[pulse]\npush_remotes = [{entry}]\n[collective]\npublish_remotes = [\"x\"{extra}]\n",
                   encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    return bare


def _peer(bare, tmp_path):
    peer = tmp_path / "peer"
    run_git(tmp_path, "clone", "-q", str(bare), str(peer))
    return peer


def _commit_on(repo, branch, name="work.txt"):
    run_git(repo, "checkout", "-q", "-b", branch)
    (repo / name).write_text("x\n", encoding="utf-8")
    run_git(repo, "add", name)
    run_git(repo, "commit", "-q", "-m", f"work on {branch}")
    run_git(repo, "checkout", "-q", "main")


def test_remotes_to_check_is_origin_plus_configured_remotes_the_checkout_has(repo, tmp_path, monkeypatch):
    _upstream(repo, tmp_path, monkeypatch, table=True, also=("https://github.com/x/absent.git",))
    assert config.remotes_to_check(repo) == ["origin", "upstream"]     # absent one skipped
    assert config.remotes_to_check(repo, env={}) == ["origin"]          # no config: origin only


def test_review_accepts_a_branch_only_a_peer_remote_carries(repo, tmp_path, monkeypatch):
    _upstream(repo, tmp_path, monkeypatch)
    _commit_on(repo, "directive/demo")
    run_git(repo, "push", "-q", "upstream", "directive/demo")          # never pushed to origin
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState("In progress", "claude", "directive/demo")) + "\n")
    state = store.update_status(path, repo, "Review", "In progress", "claude-dispatched", now=NOW)
    assert state.status == "Review"
    assert "[upstream]" in path.read_text(encoding="utf-8")            # the log names who answered


def test_review_on_no_remote_names_every_remote_tried(repo, tmp_path, monkeypatch):
    _upstream(repo, tmp_path, monkeypatch)
    _commit_on(repo, "directive/demo")
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState("In progress", "claude", "directive/demo")) + "\n")
    with pytest.raises(store.StoreError, match="on any remote — push it first") as err:
        store.update_status(path, repo, "Review", "In progress", "claude-dispatched", now=NOW)
    assert "origin: no directive/demo" in str(err.value) and "upstream: no directive/demo" in str(err.value)
    assert store.read_state(path).status == "In progress"


def test_newest_main_ref_picks_the_most_advanced_remote_main(repo, tmp_path, monkeypatch):
    bare = _upstream(repo, tmp_path, monkeypatch)
    peer = _peer(bare, tmp_path)
    (peer / "more.txt").write_text("m\n", encoding="utf-8")
    run_git(peer, "add", "more.txt")
    run_git(peer, "-c", "user.name=p", "-c", "user.email=p@e", "commit", "-q", "-m", "ahead")
    run_git(peer, "push", "-q", "origin", "main")                       # upstream's main moves on
    assert store.newest_main_ref(repo, ["origin", "upstream"], "main") == "upstream/main"
    assert store.newest_main_ref(repo, ["origin"], "main") == "origin/main"
    assert store.newest_main_ref(repo, ["origin", "upstream"], "nope") == "nope"


def test_done_accepts_work_merged_only_into_a_peer_remote_main(repo, tmp_path, monkeypatch):
    """The stale-mirror hole: the peer merged the branch on ITS remote after this
    checkout last fetched it. Done fetches every configured remote first."""
    bare = _upstream(repo, tmp_path, monkeypatch)
    _commit_on(repo, "directive/demo")
    run_git(repo, "push", "-q", "upstream", "directive/demo")
    peer = _peer(bare, tmp_path)
    run_git(peer, "-c", "user.name=p", "-c", "user.email=p@e", "merge", "-q", "--no-ff",
            "-m", "Merge directive/demo", "origin/directive/demo")
    run_git(peer, "push", "-q", "origin", "main")                       # merged on upstream only
    path = write_directive(repo, "# P\n\n" + qb.render(qb.QueueState("Review", "claude", "directive/demo")) + "\n")
    state = store.update_status(path, repo, "Done", "Review", "robert-claude", now=NOW)
    assert state.status == "Done"


# --- canonical remote (Canonical_Remote_Directive item c) ------------------------------

def _canonical(repo, tmp_path):
    """A second remote `upstream` whose URL names the canonical account, so
    canonical_remote_name resolves to it. The mirror keeps the local `origin`
    - the Tower's shape."""
    bare = tmp_path / "rfd62794" / "DemoRepo.git"
    bare.parent.mkdir(parents=True, exist_ok=True)
    run_git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    run_git(repo, "remote", "add", "upstream", str(bare))
    run_git(repo, "push", "-q", "upstream", "main")
    return bare


def _stale_mirror_fixture(repo, tmp_path):
    """The 2026-09-25 Merge_Sweep_Pulse shape: origin's copy of the branch is an
    early, superseded tip that IS an ancestor of origin/main; upstream
    (canonical) carries the real tip, still unmerged. Returns the real tip."""
    _canonical(repo, tmp_path)
    _commit_on(repo, "directive/demo")                                 # v1
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge the early tip", "directive/demo")
    run_git(repo, "push", "-q", "origin", "main")                      # mirror's main has v1
    run_git(repo, "push", "-q", "origin", "directive/demo")            # mirror's copy: v1
    run_git(repo, "checkout", "-q", "directive/demo")
    (repo / "more.txt").write_text("y\n", encoding="utf-8")
    run_git(repo, "add", "more.txt")
    run_git(repo, "commit", "-q", "-m", "the real work")
    run_git(repo, "push", "-q", "upstream", "directive/demo")          # canonical: v2, unmerged
    run_git(repo, "checkout", "-q", "main")
    return run_git(repo, "rev-parse", "directive/demo").strip()


def test_is_merged_canonical_ignores_the_stale_mirror(repo, tmp_path):
    """canonical=None keeps today's multi-remote answer (True, on origin's stale
    evidence); canonical="upstream" answers from canonical's refs alone."""
    tip = _stale_mirror_fixture(repo, tmp_path)
    assert store.is_merged(repo, "directive/demo", "main") is True      # the stale read, kept
    assert store.is_merged(repo, "directive/demo", "main",
                           canonical="upstream") is False
    assert store.is_commit_merged(repo, tip, "main", canonical="upstream") is False
    assert store.is_commit_merged(repo, tip, "main") is False            # no copy merged it


def test_is_merged_canonical_still_passes_work_canonical_merged(repo, tmp_path):
    """Narrowing must not refuse real merges: once upstream/main contains the
    branch, canonical=True answers True exactly like before."""
    bare = _canonical(repo, tmp_path)
    _commit_on(repo, "directive/demo")
    run_git(repo, "push", "-q", "upstream", "directive/demo")
    peer = _peer(bare, tmp_path)
    run_git(peer, "-c", "user.name=p", "-c", "user.email=p@e", "merge", "-q",
            "--no-ff", "-m", "Merge directive/demo", "origin/directive/demo")
    run_git(peer, "push", "-q", "origin", "main")                      # canonical's main has it
    run_git(repo, "fetch", "-q", "upstream")
    assert store.is_merged(repo, "directive/demo", "main",
                           canonical="upstream") is True


def test_is_merged_canonical_does_not_see_a_mirror_only_merge(repo, tmp_path):
    """The merge was pushed to the MIRROR's main but never to canonical's:
    the multi-remote vote reads True, canonical's narrowed view reads False."""
    _canonical(repo, tmp_path)
    _commit_on(repo, "directive/local2")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "mirror-side merge", "directive/local2")
    run_git(repo, "push", "-q", "origin", "main")              # mirror only
    assert store.is_merged(repo, "directive/local2", "main") is True
    assert store.is_merged(repo, "directive/local2", "main",
                           canonical="upstream") is False


def test_is_merged_canonical_falls_back_to_the_local_base(repo, tmp_path):
    """A canonical remote that carries no `into` ref measures the bare local
    `into` - the same fallback shape the multi-remote vote ends on."""
    bare = tmp_path / "rfd62794" / "Empty.git"
    bare.parent.mkdir(parents=True, exist_ok=True)
    run_git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    run_git(repo, "remote", "add", "emptycanon", str(bare))
    run_git(repo, "fetch", "-q", "emptycanon")              # still no emptycanon/main
    _commit_on(repo, "directive/demo")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "local merge", "directive/demo")
    assert store.is_merged(repo, "directive/demo", "main",
                           canonical="emptycanon") is True


def test_canonical_main_ref_fetches_and_names_the_canonical_ref(repo, tmp_path):
    bare = _canonical(repo, tmp_path)
    peer = _peer(bare, tmp_path)
    (peer / "m.txt").write_text("m\n", encoding="utf-8")
    run_git(peer, "add", "m.txt")
    run_git(peer, "-c", "user.name=p", "-c", "user.email=p@e", "commit", "-q", "-m", "ahead")
    run_git(peer, "push", "-q", "origin", "main")                      # canonical's main moved
    assert store.canonical_main_ref(repo, "upstream", "main") == "upstream/main"
    # and the fetch made the new tip visible
    assert run_git(repo, "rev-list", "--count", "upstream/main").strip() == "2"
    assert store.canonical_main_ref(repo, "upstream", "nope") == "nope"  # missing -> bare name


def test_done_gate_measures_canonical_not_the_stale_mirror(repo, tmp_path):
    """update_status's Done edge: the mirror's 'merged' evidence must not close
    a directive canonical still carries unmerged."""
    _stale_mirror_fixture(repo, tmp_path)
    path = write_directive(repo, "# P\n\n" + qb.render(
        qb.QueueState("Review", "claude", "directive/demo")) + "\n")
    with pytest.raises(store.StoreError, match="not merged into main") as err:
        store.update_status(path, repo, "Done", "Review", "robert-claude", now=NOW)
    assert "upstream/main" in str(err.value)
    assert store.read_state(path).status == "Review"
    # ...and the moment canonical merges it, the same write passes:
    peer = tmp_path / "peerclone"
    run_git(tmp_path, "clone", "-q", str(tmp_path / "rfd62794" / "DemoRepo.git"),
            str(peer))
    run_git(peer, "-c", "user.name=p", "-c", "user.email=p@e", "merge", "-q",
            "--no-ff", "-m", "Merge directive/demo", "origin/directive/demo")
    run_git(peer, "push", "-q", "origin", "main")
    state = store.update_status(path, repo, "Done", "Review", "robert-claude", now=NOW)
    assert state.status == "Done"


def test_review_asks_canonical_first(repo, tmp_path):
    """A branch published only to canonical must vouch even when origin leads
    the remote list - canon is tried first in remote_review_tip's order."""
    _canonical(repo, tmp_path)
    _commit_on(repo, "directive/demo")
    run_git(repo, "push", "-q", "upstream", "directive/demo")          # canonical only
    path = write_directive(repo, "# P\n\n" + qb.render(
        qb.QueueState("In progress", "claude", "directive/demo")) + "\n")
    state = store.update_status(path, repo, "Review", "In progress", "claude-dispatched", now=NOW)
    assert state.status == "Review"
    assert "[upstream]" in path.read_text(encoding="utf-8")


# --- fast-path events beside the writes ---------------------------------------------


def test_every_successful_write_announces_status_changed(repo, monkeypatch):
    """The peer's approve-time check reads these: a claim still uncommitted on
    this install shows up in the peer's events log before the git vote can see it."""
    sent = capture_announce(monkeypatch)
    path = write_directive(repo, "# Phase 1\n\nBody.\n")
    store.update_status(path, repo, "Queued", None, "robert-claude", now=NOW)
    assert sent == [("status_changed",
                     {"repo": repo.name, "directive": "Phase_1_Directive.md",
                      "from": None, "to": "Queued", "actor": "robert-claude"})]


def test_a_refused_write_announces_nothing(repo, monkeypatch):
    sent = capture_announce(monkeypatch)
    path = write_directive(repo, "# Phase 1\n")
    with pytest.raises(store.StoreError):
        store.update_status(path, repo, "Approved", "Queued", "robert-claude", now=NOW)
    assert sent == []


def test_a_review_write_also_announces_the_branch_publication(repo, monkeypatch):
    sent = capture_announce(monkeypatch)
    path = write_directive(repo, "# P\n\n" + qb.render(
        qb.QueueState("In progress", "claude", "directive/demo")) + "\n")
    _commit_on(repo, "directive/demo")
    run_git(repo, "push", "-q", "origin", "directive/demo")
    tip = run_git(repo, "rev-parse", "directive/demo").strip()
    store.update_status(path, repo, "Review", "In progress", "claude-dispatched", now=NOW)
    kinds = [k for k, _ in sent]
    assert "status_changed" in kinds and "branch_published" in kinds
    [pub] = [p for k, p in sent if k == "branch_published"]
    assert pub == {"repo": repo.name, "branch": "directive/demo",
                   "sha": tip, "remote": "origin"}


def test_a_review_on_a_peer_remote_names_that_remote(repo, tmp_path, monkeypatch):
    _upstream(repo, tmp_path, monkeypatch)
    sent = capture_announce(monkeypatch)
    _commit_on(repo, "directive/demo")
    run_git(repo, "push", "-q", "upstream", "directive/demo")
    path = write_directive(repo, "# P\n\n" + qb.render(
        qb.QueueState("In progress", "claude", "directive/demo")) + "\n")
    store.update_status(path, repo, "Review", "In progress", "claude-dispatched", now=NOW)
    [pub] = [p for k, p in sent if k == "branch_published"]
    assert pub["remote"] == "upstream"


def test_push_status_announces_main_advanced_per_remote(repo, monkeypatch):
    """A status commit pushed to a remote IS main advancing there - the peer's
    stale-mirror check needs the sha within seconds, not at the next sweep."""
    sent = capture_announce(monkeypatch)
    store.push_status(repo)
    heads = [p for k, p in sent if k == "main_advanced"]
    assert heads == [{"repo": repo.name, "remote": "origin",
                      "sha": run_git(repo, "rev-parse", "HEAD").strip(),
                      "suite": None}]


def test_a_failed_status_push_announces_nothing(repo, monkeypatch):
    sent = capture_announce(monkeypatch)
    run_git(repo, "remote", "set-url", "origin", str(repo.parent / "missing.git"))
    store.push_status(repo)
    assert sent == []


def test_an_announce_failure_never_breaks_the_write(repo, monkeypatch):
    monkeypatch.setattr(relay, "announce",
                        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("peer down")))
    path = write_directive(repo, "# P\n")
    state = store.update_status(path, repo, "Queued", None, "robert-claude", now=NOW)
    assert state.status == "Queued"


# ---- PUSH_AT_ONCE: a claim AND a Done close push at once (Small_Fixes_4 f) --------------

def _commit_status_config(monkeypatch, tmp_path):
    """commit_status = true plus a tmp state_dir - pending bookkeeping needs one."""
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f'[install]\nstate_dir = "{(tmp_path / "state").as_posix()}"\n'
                   "[queue]\ncommit_status = true\n", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))


def _origin_count(repo):
    return run_git(repo, "rev-list", "--count", "origin/main").strip()


def test_a_done_write_pushes_at_once(repo, tmp_path, monkeypatch):
    """A Done close is the other transition a peer must see now: mark_done
    commits that sat local until the next flow beat are what left a peer's
    auto-update unable to fast-forward (the failure this item fixes)."""
    _commit_status_config(monkeypatch, tmp_path)
    path = write_directive(repo, "# P\n")
    store.update_status(path, repo, "Done", None, "robert-claude",
                        note="merged by hand", now=NOW)
    run_git(repo, "fetch", "-q", "origin")
    assert _origin_count(repo) == "2"                       # committed AND pushed
    assert store.pending_repos() == []


def test_a_done_write_whose_push_fails_still_lands_in_pending(repo, tmp_path, monkeypatch):
    """Push is best-effort: a dead remote must not roll back the close - the
    repo goes to pending for the next beat, same as a failed claim push."""
    _commit_status_config(monkeypatch, tmp_path)
    run_git(repo, "remote", "set-url", "origin", str(repo.parent / "gone.git"))
    path = write_directive(repo, "# P\n")
    state = store.update_status(path, repo, "Done", None, "robert-claude",
                                note="merged by hand", now=NOW)
    assert state.status == "Done"
    assert store.pending_repos() == [str(repo.resolve())]


def test_a_blocked_write_still_waits_for_the_next_beat(repo, tmp_path, monkeypatch):
    """PUSH_AT_ONCE did not widen beyond Done: every other transition still
    commits and waits on pending."""
    _commit_status_config(monkeypatch, tmp_path)
    path = write_directive(repo, "# P\n")
    store.update_status(path, repo, "Queued", None, "robert-claude", now=NOW)
    store.update_status(path, repo, "Approved", "Queued", "robert-claude", now=NOW)
    store.update_status(path, repo, "Blocked", "Approved", "robert-claude",
                        note="run died", now=NOW)
    run_git(repo, "fetch", "-q", "origin")
    assert _origin_count(repo) == "1"                       # all three still local
    assert store.pending_repos() == [str(repo.resolve())]


# ---- stale CHERRY_PICK_HEAD: a leftover marker must not block status commits ----

def test_a_stale_cherry_pick_marker_is_cleared_and_the_commit_lands(repo, tmp_path, monkeypatch, capsys):
    """An interrupted `git pull --rebase` leaves CHERRY_PICK_HEAD naming a
    commit already in HEAD; `git commit --only` refuses while it exists
    (2026-10-15, live checkout: queue writes sat uncommitted until the marker
    was removed by hand). The commit must clear the provably-applied marker
    and land anyway."""
    _commit_status_config(monkeypatch, tmp_path)
    path = write_directive(repo, "# P\n")
    stale = run_git(repo, "rev-parse", "HEAD").strip()          # already in history
    (repo / ".git" / "CHERRY_PICK_HEAD").write_text(stale + "\n")
    state = store.update_status(path, repo, "Queued", None, "robert-claude", now=NOW)
    assert state.status == "Queued"
    assert not (repo / ".git" / "CHERRY_PICK_HEAD").exists()
    assert "Queue:" in run_git(repo, "log", "-1", "--pretty=%s")
    assert "status commit failed" not in capsys.readouterr().err


def test_a_marker_whose_pick_is_not_in_history_is_kept(repo, tmp_path, monkeypatch, capsys):
    """A marker naming a commit NOT an ancestor of HEAD may be a genuine
    interrupted pick holding work - never clear it; the write lands on disk
    and the failure stays loud, same as before."""
    _commit_status_config(monkeypatch, tmp_path)
    path = write_directive(repo, "# P\n")
    (repo / ".git" / "CHERRY_PICK_HEAD").write_text("0" * 40 + "\n")
    state = store.update_status(path, repo, "Queued", None, "robert-claude", now=NOW)
    assert state.status == "Queued"                             # the write itself lands
    assert (repo / ".git" / "CHERRY_PICK_HEAD").exists()
    assert "status commit failed" in capsys.readouterr().err


@pytest.mark.parametrize("keep", ["sequencer", "rebase-merge", "rebase-apply",
                                  "MERGE_HEAD", "REVERT_HEAD"])
def test_a_marker_with_sequence_or_merge_state_is_kept(repo, tmp_path, monkeypatch, keep):
    """A marker beside live sequencer, rebase, merge or revert state is a real
    in-flight operation - never touched even when its sha is already in history."""
    _commit_status_config(monkeypatch, tmp_path)
    path = write_directive(repo, "# P\n")
    stale = run_git(repo, "rev-parse", "HEAD").strip()
    (repo / ".git" / "CHERRY_PICK_HEAD").write_text(stale + "\n")
    if keep in ("MERGE_HEAD", "REVERT_HEAD"):
        (repo / ".git" / keep).write_text(stale + "\n")
    else:
        (repo / ".git" / keep).mkdir()
    state = store.update_status(path, repo, "Queued", None, "robert-claude", now=NOW)
    assert state.status == "Queued"
    assert (repo / ".git" / "CHERRY_PICK_HEAD").exists()


def test_an_empty_marker_is_cleared(repo):
    """An empty CHERRY_PICK_HEAD names no pick at all - meaningless, so the
    helper clears it (current git ignores an empty marker at commit time, so
    this is checked on the helper itself)."""
    (repo / ".git" / "CHERRY_PICK_HEAD").write_text("")
    assert store._clear_stale_pick_marker(repo) is True
    assert not (repo / ".git" / "CHERRY_PICK_HEAD").exists()


def test_no_marker_means_nothing_to_clear(repo):
    assert store._clear_stale_pick_marker(repo) is False


def test_a_stale_marker_behind_a_relative_gitdir_is_found(repo, tmp_path, monkeypatch, capsys):
    """A `.git` FILE holding a relative `gitdir:` (submodules,
    worktree.useRelativePaths) resolves against the .git file, not the
    process cwd - reading it by hand from another cwd missed the marker and
    the commit stayed blocked (PR #895 review). git itself must locate it."""
    _commit_status_config(monkeypatch, tmp_path)
    path = write_directive(repo, "# P\n")
    gitdir = tmp_path / "moved-gitdir"
    (repo / ".git").rename(gitdir)
    (repo / ".git").write_text("gitdir: ../../moved-gitdir\n", encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"     # one level down, unlike the repo
    elsewhere.mkdir(parents=True)
    monkeypatch.chdir(elsewhere)              # ../../moved-gitdir from here is wrong
    stale = run_git(repo, "rev-parse", "HEAD").strip()
    (gitdir / "CHERRY_PICK_HEAD").write_text(stale + "\n")
    store.update_status(path, repo, "Queued", None, "robert-claude", now=NOW)
    assert not (gitdir / "CHERRY_PICK_HEAD").exists()
    assert "Queue:" in run_git(repo, "log", "-1", "--pretty=%s")
    assert "status commit failed" not in capsys.readouterr().err


def test_a_retry_that_fails_again_stays_loud(repo, tmp_path, monkeypatch, capsys):
    """Clearing a stale marker buys exactly one retry; if that commit fails
    for another reason (here a refusing pre-commit hook) the failure is
    reported like any other and the write stays on disk."""
    _commit_status_config(monkeypatch, tmp_path)
    path = write_directive(repo, "# P\n")
    head = run_git(repo, "rev-parse", "HEAD").strip()
    (repo / ".git" / "CHERRY_PICK_HEAD").write_text(head + "\n")
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    state = store.update_status(path, repo, "Queued", None, "robert-claude", now=NOW)
    assert state.status == "Queued"                             # the write itself lands
    assert "Queued" in path.read_text(encoding="utf-8")
    assert not (repo / ".git" / "CHERRY_PICK_HEAD").exists()    # stale marker was cleared
    assert run_git(repo, "rev-parse", "HEAD").strip() == head   # but nothing committed
    assert "status commit failed" in capsys.readouterr().err


def _conflicted_pick_of_an_ancestor(repo):
    """A real single `git cherry-pick <ancestor>` that stops on a conflict:
    commit A changes pick.txt, commit B changes the same line again, then A is
    picked onto B. A is an ancestor of HEAD, yet the pick is genuinely live."""
    (repo / "pick.txt").write_text("base\n", encoding="utf-8")
    run_git(repo, "add", "pick.txt")
    run_git(repo, "commit", "-q", "-m", "base")
    (repo / "pick.txt").write_text("from A\n", encoding="utf-8")
    run_git(repo, "commit", "-q", "-am", "A")
    ancestor = run_git(repo, "rev-parse", "HEAD").strip()
    (repo / "pick.txt").write_text("from B\n", encoding="utf-8")
    run_git(repo, "commit", "-q", "-am", "B")
    head = run_git(repo, "rev-parse", "HEAD").strip()
    picked = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=test", "-c",
         "user.email=test@example.com", "cherry-pick", ancestor],
        capture_output=True, text=True)
    assert picked.returncode != 0                               # stopped on the conflict
    assert run_git(repo, "ls-files", "-u").strip()              # unmerged entries
    assert (repo / ".git" / "CHERRY_PICK_HEAD").read_text().strip() == ancestor
    assert not (repo / ".git" / "sequencer").exists()           # single pick: no sequencer
    return head


def test_a_conflicted_pick_of_an_ancestor_keeps_its_marker(repo, tmp_path, monkeypatch, capsys):
    """Ancestry alone is no proof of staleness (PR #895 review): clearing this
    marker let `commit --only` land on top of the unresolved conflict and lost
    the pick. The marker stays, nothing is committed over the conflict, and
    the status commit fails loudly exactly as it did before the helper."""
    _commit_status_config(monkeypatch, tmp_path)
    path = write_directive(repo, "# P\n")
    head = _conflicted_pick_of_an_ancestor(repo)
    state = store.update_status(path, repo, "Queued", None, "robert-claude", now=NOW)
    assert state.status == "Queued"                             # the write itself lands
    assert (repo / ".git" / "CHERRY_PICK_HEAD").exists()
    assert run_git(repo, "rev-parse", "HEAD").strip() == head   # nothing committed over it
    assert run_git(repo, "ls-files", "-u").strip()              # conflict still pending
    assert "status commit failed" in capsys.readouterr().err


def test_a_pick_conflicting_on_the_committed_path_keeps_its_marker(repo, tmp_path, monkeypatch, capsys):
    """A single pick that conflicts on the very file being committed (UU q.md):
    commit_file's own `git add` resolves that entry, so the index looks clean
    afterwards - the unmerged state must be read BEFORE staging (PR #895
    review). The marker stays and no status commit lands over the live pick,
    exactly as when any other marker is kept."""
    _commit_status_config(monkeypatch, tmp_path)
    q = write_directive(repo, "# Q\nbase\n", name="q.md")
    run_git(repo, "add", "--", "docs/directives/q.md")
    run_git(repo, "commit", "-q", "-m", "base q")
    q.write_text("# Q\nfrom Q1\n", encoding="utf-8")
    run_git(repo, "commit", "-q", "-am", "Q1")
    q1 = run_git(repo, "rev-parse", "HEAD").strip()
    q.write_text("# Q\nfrom Q2\n", encoding="utf-8")
    run_git(repo, "commit", "-q", "-am", "Q2")
    head = run_git(repo, "rev-parse", "HEAD").strip()
    picked = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=test", "-c",
         "user.email=test@example.com", "cherry-pick", q1],
        capture_output=True, text=True)
    assert picked.returncode != 0                               # stopped on the conflict
    status = run_git(repo, "status", "--porcelain", "--", "docs/directives/q.md")
    assert status.startswith("UU ")                             # conflict on q.md itself
    assert not (repo / ".git" / "sequencer").exists()           # single pick: no sequencer
    q.write_text("# Q\nstatus write\n", encoding="utf-8")      # the queue's own write
    assert store.commit_file(repo, q, "Queue: q.md status") is None
    assert (repo / ".git" / "CHERRY_PICK_HEAD").read_text().strip() == q1
    assert run_git(repo, "rev-parse", "HEAD").strip() == head   # nothing committed over it
    assert "status commit failed" in capsys.readouterr().err


def test_a_marker_beside_other_staged_work_is_kept(repo, tmp_path, monkeypatch, capsys):
    """Anything staged besides the path being committed may be a resolved or
    hand-applied pick awaiting `cherry-pick --continue` - keep the marker and
    let the status commit fail loudly rather than commit around that work."""
    _commit_status_config(monkeypatch, tmp_path)
    path = write_directive(repo, "# P\n")
    (repo / "other.txt").write_text("staged elsewhere\n", encoding="utf-8")
    run_git(repo, "add", "other.txt")
    head = run_git(repo, "rev-parse", "HEAD").strip()
    (repo / ".git" / "CHERRY_PICK_HEAD").write_text(head + "\n")
    state = store.update_status(path, repo, "Queued", None, "robert-claude", now=NOW)
    assert state.status == "Queued"
    assert (repo / ".git" / "CHERRY_PICK_HEAD").exists()
    assert run_git(repo, "rev-parse", "HEAD").strip() == head
    assert "other.txt" in run_git(repo, "diff", "--cached", "--name-only")
    assert "status commit failed" in capsys.readouterr().err


def test_a_marker_beside_only_the_committed_path_is_cleared(repo):
    """The one staged path the caller is committing is not other work."""
    path = write_directive(repo, "# P\n")
    rel = path.relative_to(repo).as_posix()
    run_git(repo, "add", "--", rel)
    head = run_git(repo, "rev-parse", "HEAD").strip()
    (repo / ".git" / "CHERRY_PICK_HEAD").write_text(head + "\n")
    assert store._clear_stale_pick_marker(repo, rel) is True
    assert not (repo / ".git" / "CHERRY_PICK_HEAD").exists()


@pytest.mark.parametrize("content", ["HEAD", "main", "short"])
def test_a_marker_that_is_not_a_full_object_id_is_kept(repo, content):
    """git writes a full hex object id; a ref name or abbreviation resolves
    through `merge-base --is-ancestor` but proves nothing about a pick."""
    if content == "short":                                      # a real, resolvable abbreviation
        content = run_git(repo, "rev-parse", "--short", "HEAD").strip()
    (repo / ".git" / "CHERRY_PICK_HEAD").write_text(content + "\n")
    assert store._clear_stale_pick_marker(repo) is False
    assert (repo / ".git" / "CHERRY_PICK_HEAD").exists()


# ---- cross-remote divergence: the stale-copy merge false-positive (Small_Fixes_4 g) ----

def _second_remote(repo, tmp_path, name="upstream"):
    bare = tmp_path / f"{name}.git"
    run_git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    run_git(repo, "remote", "add", name, str(bare))
    return bare


def _diverged_copies(repo, tmp_path):
    """The Merge_Sweep_Pulse shape (2026-09-25): the SAME branch exists on two
    remotes - origin's copy is an early tip already merged into main, while
    upstream's carries the real, still-unmerged work."""
    _second_remote(repo, tmp_path)
    _commit_on(repo, "directive/demo")                       # v1
    run_git(repo, "push", "-q", "origin", "directive/demo")
    run_git(repo, "push", "-q", "upstream", "directive/demo")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge demo", "directive/demo")
    run_git(repo, "push", "-q", "origin", "main")
    run_git(repo, "push", "-q", "upstream", "main")          # v1 merged everywhere
    run_git(repo, "checkout", "-q", "directive/demo")
    (repo / "w2.txt").write_text("y\n", encoding="utf-8")
    run_git(repo, "add", "w2.txt")
    run_git(repo, "commit", "-q", "-m", "superseding work")  # v2
    run_git(repo, "push", "-q", "upstream", "directive/demo")
    run_git(repo, "checkout", "-q", "main")


def test_merge_divergence_names_the_remote_whose_copy_is_unmerged(repo, tmp_path):
    _diverged_copies(repo, tmp_path)
    # origin's stale v1 is the ref resolved_branch_ref measures first: the
    # multi-remote vote still answers True on that weak evidence, unchanged.
    assert store.is_merged(repo, "directive/demo", "main")
    remote, sha = store.merge_divergence(repo, "directive/demo", "main")
    assert remote == "upstream"
    assert sha == run_git(repo, "rev-parse", "--short",
                          "refs/remotes/upstream/directive/demo").strip()


def test_merge_divergence_is_none_when_every_remotes_copy_agrees(repo, tmp_path):
    _second_remote(repo, tmp_path)
    _commit_on(repo, "directive/demo")
    run_git(repo, "push", "-q", "origin", "directive/demo")
    run_git(repo, "push", "-q", "upstream", "directive/demo")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge demo", "directive/demo")
    run_git(repo, "push", "-q", "origin", "main")
    run_git(repo, "push", "-q", "upstream", "main")
    assert store.is_merged(repo, "directive/demo", "main")
    assert store.merge_divergence(repo, "directive/demo", "main") is None


def test_merge_divergence_is_none_with_only_one_remote(repo):
    _commit_on(repo, "directive/demo")
    run_git(repo, "push", "-q", "origin", "directive/demo")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge demo", "directive/demo")
    run_git(repo, "push", "-q", "origin", "main")
    assert store.is_merged(repo, "directive/demo", "main")
    assert store.merge_divergence(repo, "directive/demo", "main") is None


def test_merge_divergence_is_none_when_the_branch_is_not_merged_at_all(repo, tmp_path):
    _second_remote(repo, tmp_path)
    _commit_on(repo, "directive/demo")
    run_git(repo, "push", "-q", "origin", "directive/demo")
    run_git(repo, "push", "-q", "upstream", "directive/demo")
    assert not store.is_merged(repo, "directive/demo", "main")
    assert store.merge_divergence(repo, "directive/demo", "main") is None


def test_a_status_write_with_commit_status_off_warns(repo, capsys):
    """With [queue] commit_status off the write still lands on disk but was
    never committed - the same silent-shape bug the branch-mismatch guard below
    it already warns for (WhisperUI, 2026-09-25). commit_file now says so at
    write time instead of leaving it to doctor's after-the-fact check."""
    path = write_directive(repo, "# Phase 1\n\nBody.\n")
    store.update_status(path, repo, "Queued", None, "robert-claude", now=NOW)
    err = capsys.readouterr().err
    assert "Phase_1_Directive.md" in err
    assert "commit_status is off" in err


def test_git_timeout_kills_the_whole_process_tree(tmp_path, monkeypatch):
    """A timed-out `git push` leaves its pre-push hook (a child) running; the
    kill must take the tree (taskkill /T on Windows, the process group
    elsewhere) before the unwind, or the child can still land the push."""
    killed = []
    runs = []

    class HungPopen:
        pid = 4242

        def __init__(self, argv, **kw):
            self.args = argv
            self.returncode = None

        def communicate(self, timeout=None):
            import subprocess
            raise subprocess.TimeoutExpired(self.args, timeout)

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(store.subprocess, "Popen", HungPopen)
    monkeypatch.setattr(store.subprocess, "run",
                        lambda argv, **kw: runs.append(argv))
    monkeypatch.setattr(store.os, "killpg",
                        lambda pgid, sig: killed.append((pgid, sig)), raising=False)
    monkeypatch.setattr(store.os, "getpgid", lambda pid: pid, raising=False)

    import subprocess
    with pytest.raises(subprocess.TimeoutExpired):
        store.git(tmp_path, "push", "origin", "HEAD", timeout=0.01)

    if os.name == "nt":
        assert runs == [["taskkill", "/F", "/T", "/PID", "4242"]]
    else:
        assert killed == [(4242, store.signal.SIGKILL)]
