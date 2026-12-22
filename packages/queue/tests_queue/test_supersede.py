"""supersede.check_evidence + the evidenced_supersede stamp end to end
(Supersede_With_Evidence, 2026-10-02): Blocked/Review -> Superseded for an
install Claude or an enabled delegate, on a `superseded_by:` proof measured
against the fetched merge target - a directive whose queue block reads Done on
<remote>/<into>, or a commit that is an ancestor of it.

Fixtures are temp repos only (the `repo` conftest fixture builds one with a
bare file:// origin on main); no real queue row is touched.
"""

import pytest

from directive_queue_mcp import config, queue_block as qb, service, store, supersede
from tests_queue.conftest import run_git
from tests_queue.test_service import _permissive_envelope


@pytest.fixture
def ws(repo, monkeypatch):
    """The wiring test_service's ws fixture uses, minus the dispatch stubs the
    status-write path never reaches: the queue sees the temp repo as its
    workspace, self-commits off, nothing protected."""
    monkeypatch.setattr(config, "WORKSPACE_ROOT", repo.parent)
    monkeypatch.setattr(config, "PROTECTED_REPOS", frozenset())
    monkeypatch.setattr(config, "commit_status_enabled", lambda env=None: False)
    return repo


@pytest.fixture
def delegate(monkeypatch):
    """An enabled delegate carrying a permissive [delegate] envelope - the
    pair test_service patches per delegated-write exercise (without the
    envelope, every delegated edge refuses before the write is even read)."""
    monkeypatch.setattr(config, "delegate_enabled", lambda env=None: True)
    _permissive_envelope(monkeypatch)


ROW = "Old_Directive.md"
OTHER = "Other_Directive.md"
PROOF = f"superseded_by: directive:{OTHER}"
CLAUDE_CLOUD = "robert-claude-cloud"      # an install Claude, not in HUMAN_ACTORS


def _row(repo, status="Blocked", name=ROW, push=True, branch=None):
    """A directive file with a queue block at `status`, committed and pushed so
    the remote copy (the stale-write check) matches the local one."""
    path = repo / "docs" / "directives" / name
    path.write_text("# Old\n\n" + qb.render(qb.QueueState(status, "claude", branch)) + "\n",
                    encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "row")
    if push:
        run_git(repo, "push", "-q", "origin", "main")
    return path


def _done_directive(repo, name=OTHER, push=True):
    """A directive whose queue block reads Done; pushed it exists on the merge
    target, unpushed it exists only in the working tree."""
    path = repo / "docs" / "directives" / name
    path.write_text("# Other\n\n" + qb.render(qb.QueueState("Done", "claude")) + "\n",
                    encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "other done")
    if push:
        run_git(repo, "push", "-q", "origin", "main")
    return path


def _commit_on_main(repo):
    """One more commit on main, pushed; returns its sha (an ancestor of the
    merge target)."""
    (repo / "landed.txt").write_text("work\n", encoding="utf-8")
    run_git(repo, "add", "landed.txt")
    run_git(repo, "commit", "-q", "-m", "work landed another way")
    run_git(repo, "push", "-q", "origin", "main")
    return run_git(repo, "rev-parse", "main").strip()


def _unmerged_commit(repo):
    """A commit on a local branch that never reaches the merge target."""
    run_git(repo, "checkout", "-q", "-b", "directive/unmerged")
    (repo / "w.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "w.txt")
    run_git(repo, "commit", "-q", "-m", "unmerged work")
    sha = run_git(repo, "rev-parse", "HEAD").strip()
    run_git(repo, "checkout", "-q", "main")
    return sha


# --- directive:<File>.md ------------------------------------------------------


@pytest.mark.parametrize("status", ["Blocked", "Review"])
def test_supersede_writes_on_a_done_directive_proof(ws, status):
    repo = ws
    path = _row(repo, status)
    _done_directive(repo)
    out = service.set_status("DemoRepo", ROW, "Superseded", status,
                             actor=CLAUDE_CLOUD, note=PROOF)
    assert out["status"] == "Superseded", out
    entry = store.read_state(path).log[-1]
    assert PROOF in entry
    assert f"(verified: {OTHER} on origin/main)" in entry


def test_supersede_refuses_a_working_tree_only_proof(ws):
    """Other reads Done in the working tree but the merge target never saw it -
    the working-tree copy does not count."""
    repo = ws
    path = _row(repo)
    _done_directive(repo, push=False)
    out = service.set_status("DemoRepo", ROW, "Superseded", "Blocked",
                             actor=CLAUDE_CLOUD, note=PROOF)
    assert "does not read Done on the merge target" in out["error"], out
    assert store.read_state(path).status == "Blocked"


def test_supersede_refuses_a_row_naming_itself(ws):
    repo = ws
    path = _row(repo)
    out = service.set_status("DemoRepo", ROW, "Superseded", "Blocked",
                             actor=CLAUDE_CLOUD, note=f"superseded_by: directive:{ROW}")
    assert "cannot supersede itself" in out["error"], out
    assert store.read_state(path).status == "Blocked"


def test_supersede_refuses_a_directive_not_done_on_the_target(ws):
    """Other exists on the target but its block says Review - only Done counts."""
    repo = ws
    path = _row(repo)
    _row(repo, "Review", name=OTHER)
    out = service.set_status("DemoRepo", ROW, "Superseded", "Blocked",
                             actor=CLAUDE_CLOUD, note=PROOF)
    assert "does not read Done on the merge target" in out["error"], out
    assert store.read_state(path).status == "Blocked"


# --- commit:<sha> -------------------------------------------------------------


def test_supersede_writes_on_a_merged_commit_proof(ws):
    repo = ws
    _row(repo)
    landed = _commit_on_main(repo)
    out = service.set_status("DemoRepo", ROW, "Superseded", "Blocked",
                             actor=CLAUDE_CLOUD, note=f"superseded_by: commit:{landed}")
    assert out["status"] == "Superseded", out
    assert f"(verified: {landed} on origin/main)" in \
        store.read_state(repo / "docs" / "directives" / ROW).log[-1]


def test_supersede_refuses_an_unmerged_commit(ws):
    repo = ws
    path = _row(repo)
    sha = _unmerged_commit(repo)
    out = service.set_status("DemoRepo", ROW, "Superseded", "Blocked",
                             actor=CLAUDE_CLOUD, note=f"superseded_by: commit:{sha}")
    assert "not an ancestor" in out["error"], out
    assert store.read_state(path).status == "Blocked"


def test_supersede_refuses_an_unknown_sha(ws):
    repo = ws
    path = _row(repo)
    out = service.set_status("DemoRepo", ROW, "Superseded", "Blocked",
                             actor=CLAUDE_CLOUD, note="superseded_by: commit:" + "0" * 40)
    assert "does not resolve to a commit" in out["error"], out
    assert store.read_state(path).status == "Blocked"


# --- notes, actors, edges ------------------------------------------------------


def test_supersede_refuses_a_missing_note(ws):
    repo = ws
    path = _row(repo)
    _done_directive(repo)
    out = service.set_status("DemoRepo", ROW, "Superseded", "Blocked", actor=CLAUDE_CLOUD)
    assert "Robert's call" in out["error"], out
    assert store.read_state(path).status == "Blocked"


def test_supersede_refuses_a_malformed_note(ws):
    repo = ws
    path = _row(repo)
    _done_directive(repo)
    out = service.set_status("DemoRepo", ROW, "Superseded", "Blocked",
                             actor=CLAUDE_CLOUD, note="superseded_by: garbage")
    assert "unknown evidence" in out["error"], out
    assert store.read_state(path).status == "Blocked"


def test_supersede_refuses_a_dispatched_actor_even_with_a_valid_proof(ws):
    repo = ws
    path = _row(repo)
    _done_directive(repo)
    out = service.set_status("DemoRepo", ROW, "Superseded", "Blocked",
                             actor="devin", note=PROOF)
    assert "Robert's call" in out["error"], out
    assert store.read_state(path).status == "Blocked"


def test_supersede_refuses_a_delegate_without_the_opt_in(ws, monkeypatch):
    repo = ws
    path = _row(repo)
    _done_directive(repo)
    monkeypatch.setattr(config, "delegate_enabled", lambda env=None: False)
    out = service.set_status("DemoRepo", ROW, "Superseded", "Blocked",
                             actor="devin-overseer", note=PROOF)
    assert "Robert's call" in out["error"], out
    assert store.read_state(path).status == "Blocked"


def test_supersede_writes_for_an_enabled_delegate(ws, delegate):
    repo = ws
    path = _row(repo)
    _done_directive(repo)
    out = service.set_status("DemoRepo", ROW, "Superseded", "Blocked",
                             actor="devin-overseer", note=PROOF)
    assert out["status"] == "Superseded", out
    assert "devin-overseer (delegated) · Blocked → Superseded" in \
        store.read_state(path).log[-1]


@pytest.mark.parametrize("status", ["Blocked", "Review"])
def test_supersede_delegate_keeps_a_directive_proof_intact(ws, delegate, status):
    """The PR-504 ordering bug: the envelope's `; under delegate.envelope`
    tag joined the note BEFORE the supersede gate parsed it, so
    check_evidence looked up a directive literally named
    '<File>.md; under delegate.envelope' and every delegated Supersede
    refused. The gate now reads the caller's note and the tag rides after
    the verified form."""
    repo = ws
    path = _row(repo, status)
    _done_directive(repo)
    out = service.set_status("DemoRepo", ROW, "Superseded", status,
                             actor="devin-overseer", note=PROOF)
    assert out["status"] == "Superseded", out
    entry = store.read_state(path).log[-1]
    assert PROOF in entry
    assert f"(verified: {OTHER} on origin/main)" in entry
    assert "under delegate.envelope" in entry


@pytest.mark.parametrize("status", ["Blocked", "Review"])
def test_supersede_delegate_keeps_a_commit_proof_intact(ws, delegate, status):
    """Same ordering for the commit:<sha> form: the tag tail made the sha
    fail the hex check, so the proof refused as unresolvable."""
    repo = ws
    path = _row(repo, status)
    landed = _commit_on_main(repo)
    out = service.set_status("DemoRepo", ROW, "Superseded", status,
                             actor="devin-overseer",
                             note=f"superseded_by: commit:{landed}")
    assert out["status"] == "Superseded", out
    entry = store.read_state(path).log[-1]
    assert f"superseded_by: commit:{landed}" in entry
    assert f"(verified: {landed} on origin/main)" in entry


def test_supersede_still_refuses_a_queued_row_with_a_valid_proof(ws):
    """The stamp covers Blocked/Review only: Queued -> Superseded stays
    human-only even when the proof itself would check out."""
    repo = ws
    path = _row(repo, "Queued")
    _done_directive(repo)
    out = service.set_status("DemoRepo", ROW, "Superseded", "Queued",
                             actor=CLAUDE_CLOUD, note=PROOF)
    assert "Robert's call" in out["error"], out
    assert store.read_state(path).status == "Queued"


def test_supersede_lets_a_human_write_without_a_note(ws):
    repo = ws
    _row(repo)
    out = service.set_status("DemoRepo", ROW, "Superseded", "Blocked",
                             actor="robert-claude")
    assert out["status"] == "Superseded", out


# --- mark_done(superseded_by=...) ----------------------------------------------


def test_mark_done_superseded_by_skips_the_own_branch_gate(ws):
    """The row's own branch is pushed but unmerged - the close that refused
    before lands on the named proof instead (Silver_D0's shape)."""
    repo = ws
    path = _row(repo, "Blocked", branch="directive/old")
    run_git(repo, "checkout", "-q", "-b", "directive/old")
    (repo / "w.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "w.txt")
    run_git(repo, "commit", "-q", "-m", "work on the row's branch")
    run_git(repo, "push", "-q", "origin", "directive/old")
    run_git(repo, "checkout", "-q", "main")
    _done_directive(repo)
    out = service.mark_done("DemoRepo", ROW, actor=CLAUDE_CLOUD,
                            outcome="Superseded", superseded_by=f"directive:{OTHER}")
    assert out["status"] == "Superseded", out
    assert "(verified:" in store.read_state(path).log[-1]


def test_mark_done_superseded_by_accepts_a_commit_proof(ws):
    repo = ws
    _row(repo, "Review")
    landed = _commit_on_main(repo)
    out = service.mark_done("DemoRepo", ROW, actor=CLAUDE_CLOUD,
                            outcome="Superseded", superseded_by=f"commit:{landed}")
    assert out["status"] == "Superseded", out


def test_mark_done_superseded_by_refuses_a_bad_proof(ws):
    repo = ws
    path = _row(repo)
    out = service.mark_done("DemoRepo", ROW, actor=CLAUDE_CLOUD,
                            outcome="Superseded", superseded_by="commit:" + "1" * 40)
    assert "does not resolve to a commit" in out["error"], out
    assert store.read_state(path).status == "Blocked"


def test_mark_done_superseded_by_needs_the_superseded_outcome(ws):
    repo = ws
    path = _row(repo)
    _done_directive(repo)
    out = service.mark_done("DemoRepo", ROW, actor="robert-claude",
                            outcome="Done", superseded_by=f"directive:{OTHER}")
    assert "Superseded" in out["error"], out
    assert store.read_state(path).status == "Blocked"


def test_mark_done_without_superseded_by_is_unchanged(ws):
    """A Superseded close with no named evidence keeps the own-branch gate."""
    repo = ws
    path = _row(repo)
    out = service.mark_done("DemoRepo", ROW, actor=CLAUDE_CLOUD, outcome="Superseded")
    assert "Robert's call" in out["error"], out          # human-only without the note
    assert store.read_state(path).status == "Blocked"


# --- check_evidence directly ---------------------------------------------------


def test_check_evidence_refuses_empty_and_unknown_forms(ws):
    repo = ws
    _row(repo)
    info = service._find("DemoRepo", ROW)
    assert supersede.check_evidence(repo, info, qb.QueueState("Blocked"), "",
                                    "main", None) is not None
    assert "unknown evidence" in supersede.check_evidence(
        repo, info, qb.QueueState("Blocked"), "branch:foo", "main", None)
    assert "not a directive filename" in supersede.check_evidence(
        repo, info, qb.QueueState("Blocked"), "directive:../x.md", "main", None)


def test_check_evidence_accepts_a_done_directive_on_the_target(ws):
    repo = ws
    _row(repo)
    info = service._find("DemoRepo", ROW)
    _done_directive(repo)
    assert supersede.check_evidence(repo, info, qb.QueueState("Blocked"),
                                    f"directive:{OTHER}", "main", None) is None
