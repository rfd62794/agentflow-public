from directive_queue_mcp import gates, queue_block as qb
from tests_queue.conftest import run_git


def _dep_file(repo, name, state):
    path = repo / "docs" / "directives" / name
    path.write_text("# Dep\n\n" + qb.render(state) + "\n", encoding="utf-8")
    return path


def _unmet(repo, workspace, depends_on):
    state = qb.QueueState("Approved", "devin", "directive/gated", depends_on=list(depends_on))
    return gates.unmet(repo, state, workspace, gates.default_seams())


def _work_branch(repo, branch="directive/dep"):
    run_git(repo, "checkout", "-q", "-b", branch)
    (repo / "w.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "w.txt")
    run_git(repo, "commit", "-q", "-m", "w")
    run_git(repo, "checkout", "-q", "main")


def test_no_depends_on_is_never_held(repo):
    assert _unmet("DemoRepo", repo.parent, []) == []


def test_a_done_dependency_is_met(repo):
    _dep_file(repo, "Dep.md", qb.QueueState("Done", "devin", "directive/demorepo-dep"))
    assert _unmet("DemoRepo", repo.parent, ["Dep.md"]) == []


def test_a_missing_dependency_is_unmet_never_silent(repo):
    assert _unmet("DemoRepo", repo.parent, ["Gone.md"]) == ["Gone.md: not found"]


def test_an_unfinished_dependency_names_its_status(repo):
    _dep_file(repo, "Dep.md", qb.QueueState("Queued", "devin"))
    assert _unmet("DemoRepo", repo.parent, ["Dep.md"]) == ["Dep.md is Queued"]


def test_a_blocked_or_superseded_dependency_is_reported(repo):
    _dep_file(repo, "B.md", qb.QueueState("Blocked", "devin", "directive/b"))
    _dep_file(repo, "S.md", qb.QueueState("Superseded", "devin"))
    assert _unmet("DemoRepo", repo.parent, ["B.md", "S.md"]) == [
        "B.md is Blocked", "S.md was superseded - re-point Depends on"]


def test_a_superseded_dep_whose_evidence_commit_is_on_main_is_met(repo):
    """Superseded + `commit:<sha>` evidence where the sha is an ancestor of the
    dep repo's default branch: the supersede gate verified that proof at write
    time, so the dependent's work is verifiably on main and the gate opens."""
    sha = run_git(repo, "rev-parse", "main").strip()
    _dep_file(repo, "Dep.md", qb.QueueState(
        "Superseded", "devin",
        log=(f"2026-10-06 00:00 · devin · Review → Superseded — "
             f"superseded_by: commit:{sha} (verified: {sha} on origin/main)",)))
    assert _unmet("DemoRepo", repo.parent, ["Dep.md"]) == []


def test_a_superseded_dep_whose_evidence_commit_never_landed_still_holds(repo):
    """A commit:<sha> that is not an ancestor of the base proves nothing - the
    dep stays unmet and the held line is unchanged."""
    _work_branch(repo)
    sha = run_git(repo, "rev-parse", "directive/dep").strip()
    _dep_file(repo, "Dep.md", qb.QueueState(
        "Superseded", "devin",
        log=(f"2026-10-06 00:00 · devin · Review → Superseded — "
             f"superseded_by: commit:{sha}",)))
    assert _unmet("DemoRepo", repo.parent, ["Dep.md"]) == [
        "Dep.md was superseded - re-point Depends on"]


def test_a_superseded_dep_with_directive_evidence_still_holds(repo):
    """`directive:<file>` evidence points at a successor whose work may still be
    pending - only a landed commit can satisfy the gate."""
    _dep_file(repo, "Dep.md", qb.QueueState(
        "Superseded", "devin",
        log=("2026-10-06 00:00 · devin · Review → Superseded — "
             "superseded_by: directive:Newer.md "
             "(verified: Newer.md on origin/main)",)))
    assert _unmet("DemoRepo", repo.parent, ["Dep.md"]) == [
        "Dep.md was superseded - re-point Depends on"]


def test_a_superseded_dep_whose_close_carries_no_commit_still_holds(repo):
    """A `→ Superseded` log entry with no `commit:<sha>` token at all - a
    note-free human close - gives commit_merged nothing to check: the dep
    stays unmet."""
    _dep_file(repo, "Dep.md", qb.QueueState(
        "Superseded", "devin",
        log=("2026-10-06 00:00 · robert · Review → Superseded — "
             "folded into newer work",)))
    assert _unmet("DemoRepo", repo.parent, ["Dep.md"]) == [
        "Dep.md was superseded - re-point Depends on"]


def test_a_superseded_dep_whose_evidence_sha_is_missing_from_the_repo_still_holds(repo):
    """`commit:<sha>` naming a commit the dep repo does not have - a typo'd or
    foreign sha - is no proof the work landed: commit_merged returns False
    and the dep stays unmet."""
    _dep_file(repo, "Dep.md", qb.QueueState(
        "Superseded", "devin",
        log=("2026-10-06 00:00 · devin · Review → Superseded — "
             "superseded_by: commit:0000000000000000000000000000000000000001",)))
    assert _unmet("DemoRepo", repo.parent, ["Dep.md"]) == [
        "Dep.md was superseded - re-point Depends on"]


def test_a_superseded_dep_on_an_unreachable_repo_still_holds(repo, tmp_path):
    """The dep's directive file reads fine but its repo is not a git checkout
    git can answer for: every probe fails, commit_merged returns False, and
    even a well-formed commit:<sha> cannot satisfy the gate."""
    other = tmp_path / "ws" / "OtherRepo"          # a plain dir, never git-init'd
    (other / "docs" / "directives").mkdir(parents=True)
    sha = run_git(repo, "rev-parse", "main").strip()
    _dep_file(other, "Dep.md", qb.QueueState(
        "Superseded", "devin",
        log=(f"2026-10-06 00:00 · devin · Review → Superseded — "
             f"superseded_by: commit:{sha}",)))
    assert _unmet("DemoRepo", repo.parent, ["OtherRepo:Dep.md"]) == [
        "OtherRepo:Dep.md was superseded - re-point Depends on"]


def test_a_review_dependency_waits_for_its_branch_to_merge(repo):
    _work_branch(repo)
    _dep_file(repo, "Dep.md", qb.QueueState("Review", "devin", "directive/dep", "main"))
    assert _unmet("DemoRepo", repo.parent, ["Dep.md"]) == ["Dep.md is in Review, not yet merged"]
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge dep", "directive/dep")
    run_git(repo, "push", "-q", "origin", "main")   # the remote-tracking ref is the measure
    assert _unmet("DemoRepo", repo.parent, ["Dep.md"]) == []


def test_a_review_dependency_whose_only_commits_are_queue_blocks_still_waits(repo):
    """Review + merged is only satisfied when the branch carries real work — the
    same ruler mark_done uses."""
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/dep")
    _dep_file(repo, "Dep.md", qb.QueueState("Review", "devin", "directive/dep", "main",
                                           base_commit=base))
    run_git(repo, "add", "docs/directives/Dep.md")
    run_git(repo, "commit", "-q", "-m", "queue bookkeeping")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge dep", "directive/dep")
    run_git(repo, "push", "-q", "origin", "main")   # merged on the remote, still no real work
    assert _unmet("DemoRepo", repo.parent, ["Dep.md"]) == ["Dep.md is in Review, not yet merged"]


def test_a_review_dependency_with_a_deleted_merged_branch_is_met(repo):
    """The verdict's case: the dep's branch was deleted after its work merged,
    so the recorded Head commit - not the live ref - proves the landing and
    the gate opens."""
    _work_branch(repo)
    head = run_git(repo, "rev-parse", "directive/dep").strip()
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge dep", "directive/dep")
    run_git(repo, "push", "-q", "origin", "main")
    run_git(repo, "branch", "-q", "-D", "directive/dep")
    _dep_file(repo, "Dep.md", qb.QueueState("Review", "devin", "directive/dep",
                                            head_commit=head))
    assert _unmet("DemoRepo", repo.parent, ["Dep.md"]) == []


def test_a_review_dependency_with_a_deleted_unmerged_branch_still_waits(repo):
    """A recorded head that never landed keeps the dep unmet with today's
    line - `unmerged` is measured, never softened."""
    _work_branch(repo)
    head = run_git(repo, "rev-parse", "directive/dep").strip()
    run_git(repo, "branch", "-q", "-D", "directive/dep")
    _dep_file(repo, "Dep.md", qb.QueueState("Review", "devin", "directive/dep",
                                            head_commit=head))
    assert _unmet("DemoRepo", repo.parent, ["Dep.md"]) == ["Dep.md is in Review, not yet merged"]


def test_a_review_dependency_with_an_unfetched_head_names_the_reason(repo):
    """A recorded head this checkout cannot fetch is `unknown`: the dep stays
    unmet and the held line carries why, never a quiet 'not yet merged'."""
    _dep_file(repo, "Dep.md", qb.QueueState("Review", "devin", "directive/dep",
                                            head_commit="f" * 40))
    (held,) = _unmet("DemoRepo", repo.parent, ["Dep.md"])
    assert held.startswith("Dep.md is in Review, cannot verify merge state: ")


def test_a_cross_repo_dependency_resolves_in_the_other_repo(repo, tmp_path):
    other = tmp_path / "ws" / "OtherRepo"
    (other / "docs" / "directives").mkdir(parents=True)
    _dep_file(other, "Dep.md", qb.QueueState("Done", "devin"))
    assert _unmet("DemoRepo", repo.parent, ["OtherRepo:Dep.md"]) == []
    assert _unmet("DemoRepo", repo.parent, ["OtherRepo:Gone.md"]) == ["OtherRepo:Gone.md: not found"]


# --- offline_seams: the advisory gate (decisions digest, health) ------------


def _unmet_offline(repo, workspace, depends_on):
    state = qb.QueueState("Approved", "devin", "directive/gated", depends_on=list(depends_on))
    return gates.unmet(repo, state, workspace, gates.offline_seams())


def test_offline_seams_answer_a_done_dependency(repo):
    _dep_file(repo, "Dep.md", qb.QueueState("Done", "devin", "directive/demorepo-dep"))
    assert _unmet_offline("DemoRepo", repo.parent, ["Dep.md"]) == []


def test_offline_seams_prove_a_merged_review_dep_from_local_refs(repo):
    """Local git already answers the live-branch case - no fetch needed."""
    _work_branch(repo)
    _dep_file(repo, "Dep.md", qb.QueueState("Review", "devin", "directive/dep", "main"))
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge dep", "directive/dep")
    run_git(repo, "push", "-q", "origin", "main")
    assert _unmet_offline("DemoRepo", repo.parent, ["Dep.md"]) == []


def test_offline_seams_hold_a_review_dep_they_cannot_prove(repo):
    """A recorded head needs merge_evidence's bounded fetches; the offline
    verdict refuses to claim either way, so the dep reads held with the
    unknown reason - never silently met, never a plain 'not yet merged'."""
    _dep_file(repo, "Dep.md", qb.QueueState("Review", "devin", "directive/dep",
                                            head_commit="f" * 40))
    (held,) = _unmet_offline("DemoRepo", repo.parent, ["Dep.md"])
    assert held.startswith("Dep.md is in Review, cannot verify merge state: ")
    assert "offline read" in held


# --- the dep-cycle diagnostic (sub-tasks spec S9) ----------------------------------


def test_a_dep_cycle_is_named_in_the_unmet_lines(repo):
    """A -> B -> A still holds (B stays Queued forever) but the reason now names
    the deadlock instead of looking like ordinary unfinished work."""
    _dep_file(repo, "B.md", qb.QueueState("Queued", "devin", depends_on=["A.md"]))
    state = qb.QueueState("Approved", "devin", "directive/gated", depends_on=["B.md"])
    out = gates.unmet("DemoRepo", state, repo.parent, gates.default_seams(), file="A.md")
    assert out == ["B.md is Queued", "dep cycle: A.md -> B.md -> A.md"]


def test_a_longer_cycle_names_every_member(repo):
    _dep_file(repo, "B.md", qb.QueueState("Queued", "devin", depends_on=["C.md"]))
    _dep_file(repo, "C.md", qb.QueueState("Queued", "devin", depends_on=["A.md"]))
    state = qb.QueueState("Approved", "devin", "directive/gated", depends_on=["B.md"])
    out = gates.unmet("DemoRepo", state, repo.parent, gates.default_seams(), file="A.md")
    assert "dep cycle: A.md -> B.md -> C.md -> A.md" in out


def test_a_self_dependency_is_a_cycle_of_one(repo):
    state = qb.QueueState("Approved", "devin", "directive/gated", depends_on=["A.md"])
    out = gates.unmet("DemoRepo", state, repo.parent, gates.default_seams(), file="A.md")
    assert "dep cycle: A.md -> A.md" in out


def test_a_cycle_downstream_of_the_deps_is_reported_too(repo):
    """The deadlock need not loop through the directive itself: B and C holding
    each other is the reason A can never dispatch."""
    _dep_file(repo, "B.md", qb.QueueState("Queued", "devin", depends_on=["C.md"]))
    _dep_file(repo, "C.md", qb.QueueState("Queued", "devin", depends_on=["B.md"]))
    state = qb.QueueState("Approved", "devin", "directive/gated", depends_on=["B.md"])
    out = gates.unmet("DemoRepo", state, repo.parent, gates.default_seams(), file="A.md")
    assert "dep cycle: B.md -> C.md -> B.md" in out


def test_an_acyclic_diamond_reports_no_cycle(repo):
    """Shared dependencies are not cycles: revisiting a fully-explored node
    must not fire the diagnostic."""
    _dep_file(repo, "B.md", qb.QueueState("Queued", "devin", depends_on=["D.md"]))
    _dep_file(repo, "C.md", qb.QueueState("Queued", "devin", depends_on=["D.md"]))
    _dep_file(repo, "D.md", qb.QueueState("Done", "devin"))
    state = qb.QueueState("Approved", "devin", "directive/gated", depends_on=["B.md", "C.md"])
    out = gates.unmet("DemoRepo", state, repo.parent, gates.default_seams(), file="A.md")
    assert not any(line.startswith("dep cycle:") for line in out)


def test_held_keeps_the_cycle_line(repo):
    """The digest reads held() — the cycle must survive that filter or the
    deadlock is silent again."""
    lines = ["B.md is Queued", "dep cycle: A.md -> B.md -> A.md"]
    assert gates.held(lines, ["B.md"]) == ["B.md", "dep cycle: A.md -> B.md -> A.md"]
