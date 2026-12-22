"""merge_evidence — the one recorded-head-verified "did this row's work land?" verdict.

The 2026-10-03 incident this module exists for: a tick moved
Merge_Evidence_Ancestry_Verified from Blocked to Review as "already merged
at dd0d3018" - an unrelated lint commit on main whose message matched the
row's branch name, while the row's recorded Head commit 00dfa855 was never
an ancestor of main. Every shape here is a temp-repo fixture on the `repo`
conftest fixture (bare file:// origin on main); the verdict never raises, so
every test asserts a kind, not an exception.
"""

from pathlib import Path
from types import SimpleNamespace

import pytest

from directive_queue_mcp import (already_on_main, config, merge_evidence,
                                 service, store)
from directive_queue_mcp import queue_block as qb

from tests_queue.conftest import run_git


def _commit(repo, relpath, content, msg):
    path = repo / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    run_git(repo, "add", "--", relpath)
    run_git(repo, "commit", "-q", "-m", msg)
    return run_git(repo, "rev-parse", "HEAD").strip()


def _state(branch="directive/x", base=None, head=None, status="Blocked"):
    return qb.QueueState(status, "claude", branch, base_commit=base,
                         head_commit=head)


def _ev(repo, state, into="main", text=""):
    return merge_evidence.evidence(repo, state, into, directive_text=text)


def _directive(repo, text, name="Phase_1_Directive.md"):
    path = repo / "docs" / "directives" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


_SCOPE = "# P\n\n## Scope\n\n- `src/work.py`\n"


# --- the authoritative recorded head ------------------------------------------


def test_a_recorded_head_on_the_target_is_merged(repo):
    """The ordinary close: the Review write recorded the branch tip, the tip
    merged, the sha is an ancestor even though the branch ref moved on."""
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/x")
    head = _commit(repo, "src/work.py", "w\n", "the work")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge x", "directive/x")
    run_git(repo, "push", "-q", "origin", "main")

    out = _ev(repo, _state(base=base, head=head))
    assert out.kind == "merged"
    assert out.how == "ancestor"
    assert out.sha == head


def test_the_repro_resync_merge_commit_does_not_fake_a_landing(repo):
    """The 2026-10-03 shape: the recorded head sits past a resync merge that
    pulled main into the branch (so a base..tip range reaches main-side
    commits) and a coverage-only commit landed on main meanwhile. The head
    itself is not an ancestor - unmerged, never 'already merged'."""
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/x")
    _commit(repo, "src/work.py", "w\n", "the work")
    run_git(repo, "checkout", "-q", "main")
    # Main moves - an unrelated commit whose only diff is docs/coverage/.
    _commit(repo, "docs/coverage/latest.json", "{}\n", "coverage: snapshot refresh")
    run_git(repo, "push", "-q", "origin", "main")
    # The branch resyncs: a merge pulls main INTO the branch. rev-list base..tip
    # now reaches the coverage commit through the merge's second parent.
    run_git(repo, "checkout", "-q", "directive/x")
    run_git(repo, "merge", "-q", "-m", "resync main into x", "main")
    head = run_git(repo, "rev-parse", "HEAD").strip()
    run_git(repo, "checkout", "-q", "main")
    # And the one thing that must never count: a merge commit on main naming the
    # branch while carrying unrelated work (the old is_merged grep proof).
    run_git(repo, "checkout", "-q", "-b", "other")
    _commit(repo, "unrelated.txt", "u\n", "other work")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m",
            "Merge branch 'directive/x'", "other")
    run_git(repo, "push", "-q", "origin", "main")

    assert head not in run_git(repo, "rev-list", "main").split()
    out = _ev(repo, _state(base=base, head=head))
    assert out.kind == "unmerged", out.reason
    # The message-matching proof itself is gone: a merge commit naming the
    # branch on the target proves nothing now.
    assert store.is_merged(repo, "directive/x", "main") is False


def test_an_unrelated_main_commit_naming_the_branch_is_not_evidence(repo, monkeypatch):
    """The dd0d3018 false-positive, cut to its core: a commit on main whose
    message names the row's branch while the recorded head is not an ancestor
    - unmerged, and neither service probe reads it as landed."""
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/x")
    head = _commit(repo, "src/work.py", "w\n", "the work")
    run_git(repo, "checkout", "-q", "main")
    _commit(repo, "src/lint.py", "l\n", "lint fixes for directive/x")
    run_git(repo, "push", "-q", "origin", "main")
    run_git(repo, "branch", "-q", "-D", "directive/x")

    out = _ev(repo, _state(base=base, head=head))
    assert out.kind == "unmerged", out.reason
    assert head not in run_git(repo, "rev-list", "origin/main").split()

    monkeypatch.setattr(config, "WORKSPACE_ROOT", repo.parent)
    _directive(repo, "# P\n\n" + qb.render(_state(base=base, head=head)) + "\n")
    assert service.landed_sha("DemoRepo", "Phase_1_Directive.md") is None
    assert service.merge_verdict("DemoRepo", "Phase_1_Directive.md").kind == "unmerged"


def test_a_branch_tip_only_at_base_is_unmeasurable(repo):
    """A branch that never diverged - its tip is just an older commit of the
    target - carries nothing to measure: unknown, not unmerged. Nothing about
    the ref proves the row's work was never done - it could equally be a
    stale mirror pointer - so the honest answer is 'cannot tell'."""
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "branch", "directive/x", base)
    run_git(repo, "push", "-q", "origin", "main")

    out = _ev(repo, _state(base=base))
    assert out.kind == "unknown", out.reason


def test_a_live_unmerged_branch_is_unmerged(repo):
    """Real work on a live branch, none of it on the target: measured work
    that did not land is the one true unmerged - the shape a re-dispatch
    still needs to see."""
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/x")
    _commit(repo, "src/work.py", "w\n", "the work")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "push", "-q", "origin", "main")

    out = _ev(repo, _state(base=base), text=_SCOPE)
    assert out.kind == "unmerged", out.reason


# --- deleted-after-merge branches ----------------------------------------------


def test_a_deleted_branch_still_proves_merged_by_its_recorded_head(repo):
    """The 2026-09-25 ExampleMCP shape: branch merged, then deleted on every
    remote. The ref is gone; the recorded head's ancestry is the whole proof."""
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/x")
    head = _commit(repo, "src/work.py", "w\n", "the work")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge x", "directive/x")
    run_git(repo, "push", "-q", "origin", "main")
    run_git(repo, "branch", "-q", "-D", "directive/x")

    out = _ev(repo, _state(base=base, head=head))
    assert out.kind == "merged"
    assert out.how == "ancestor"
    assert out.sha == head


def test_a_deleted_squash_merged_branch_proves_by_containment(repo):
    """The 7de4f37b/PR #444 shape: a squash merge leaves the recorded head off
    main's ancestry entirely - merge-tree containment is the only proof."""
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "push", "-q", "origin", "main")
    run_git(repo, "checkout", "-q", "-b", "directive/x")
    _commit(repo, "src/app.py", "v1\n", "work one")
    head = _commit(repo, "src/extra.py", "e\n", "work two")
    run_git(repo, "checkout", "-q", "main")
    # What GitHub's squash button leaves: one commit on main carrying the same
    # changes, unrelated to the branch by ancestry.
    (repo / "src").mkdir(exist_ok=True)
    for p, c in (("src/app.py", "v1\n"), ("src/extra.py", "e\n")):
        (repo / p).write_text(c, encoding="utf-8")
        run_git(repo, "add", "--", p)
    run_git(repo, "commit", "-q", "-m", "squash PR")
    run_git(repo, "push", "-q", "origin", "main")
    run_git(repo, "branch", "-q", "-D", "directive/x")

    assert head not in run_git(repo, "rev-list", "main").split()
    out = _ev(repo, _state(base=base, head=head))
    assert out.kind == "merged"
    assert out.how == "squash_contained"


def test_a_deleted_unmerged_branch_names_the_lost_work(repo):
    """Head resolvable, not ancestor, not contained, ref gone: unmerged, and
    the reason says the work may be lost - never a silent answer."""
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/x")
    head = _commit(repo, "src/work.py", "w\n", "the work")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "branch", "-q", "-D", "directive/x")

    out = _ev(repo, _state(base=base, head=head))
    assert out.kind == "unmerged"
    assert "deleted" in out.reason
    assert "lost" in out.reason


# --- unknown: the third answer --------------------------------------------------


def test_an_unfetchable_recorded_head_is_unknown(repo):
    """A recorded head no remote can supply is 'I cannot tell' - never
    unmerged, never merged. ensure_head's refusal text is the reason."""
    out = _ev(repo, _state(head="f" * 40))
    assert out.kind == "unknown"
    assert "f" * 12 in out.reason


def test_a_fetchable_recorded_head_is_judged_normally(repo, tmp_path):
    """The head survives on the remote after its branch is deleted:
    ensure_head's bounded fetch lands it and the verdict measures it."""
    base = run_git(repo, "rev-parse", "main").strip()
    # A second clone commits work on a branch, merges it to main, pushes main -
    # this clone has never seen the work sha.
    ws = repo.parent.parent
    other = ws / "peer"
    run_git(ws, "clone", "-q", str(ws / "origin.git"), str(other))
    run_git(other, "checkout", "-q", "-b", "directive/x")
    (other / "src").mkdir(exist_ok=True)
    (other / "src" / "peer.py").write_text("peer\n", encoding="utf-8")
    run_git(other, "add", ".")
    run_git(other, "commit", "-q", "-m", "peer work")
    head = run_git(other, "rev-parse", "HEAD").strip()
    run_git(other, "checkout", "-q", "main")
    run_git(other, "merge", "-q", "--no-ff", "-m", "merge x", "directive/x")
    run_git(other, "push", "-q", "origin", "main")
    assert head not in run_git(repo, "rev-list", "--all").split()

    out = _ev(repo, _state(branch="directive/x", base=base, head=head))
    assert out.kind == "merged", out.reason
    assert out.sha == head


def test_docs_and_coverage_only_changes_are_never_work(repo):
    """A recorded head whose whole diff sits under docs/ (a coverage refresh,
    queue bookkeeping) carries no work of its own past Base: work_commit
    reduces it to nothing, which is unmeasurable - unknown, never merged."""
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/x")
    head = _commit(repo, "docs/coverage/latest.json", "{}\n", "coverage refresh")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "push", "-q", "origin", "main")

    out = _ev(repo, _state(base=base, head=head))
    assert out.kind == "unknown", out.reason
    assert out.sha == head


def test_a_main_side_coverage_commit_proves_nothing(repo):
    """The other half of the false-positive pair: a branch parked at Base and
    a coverage-only commit on main since Base is zero evidence - a recorded
    ref with nothing measurable behind it answers unknown, not merged."""
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "branch", "directive/x", base)
    _commit(repo, "docs/coverage/latest.json", "{}\n", "coverage: snapshot refresh")
    run_git(repo, "push", "-q", "origin", "main")

    out = _ev(repo, _state(base=base))
    assert out.kind == "unknown", out.reason


def test_no_head_and_no_branch_without_scope_is_unmerged(repo):
    """Nothing recorded - no Head commit, no Branch, no scope proof of a
    landing - is the one clean unmerged: nothing exists that could have
    landed, so there is nothing left to be unsure about."""
    out = _ev(repo, _state(branch=None), text="# P\n\nno scope\n")
    assert out.kind == "unmerged"


def test_a_git_failure_inside_the_probe_is_unknown(repo):
    def boom(root, *a, **k):
        raise OSError("disk gone")

    out = merge_evidence.evidence(repo, _state(head="a" * 40), "main", git=boom)
    assert out.kind == "unknown"


# --- the landed proof for rows with no work of their own ------------------------


def test_a_branch_at_base_with_landed_scope_files_is_landed(repo):
    """The 2026-09-30 shape: the branch sits at Base while the directive's
    declared scope landed on the target - the row lost track of a landing
    that happened under another branch. already_on_main's tightened proof
    needs a scope path created since Base (or a recorded-head attribution);
    here the landing commit creates the scope file."""
    _commit(repo, "src/app.py", "v0\n", "seed app")
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "branch", "directive/x", base)
    landed = _commit(repo, "src/new_app.py", "v1\n", "work landed elsewhere")
    run_git(repo, "push", "-q", "origin", "main")

    text = "# P\n\n## Scope\n\n- `src/new_app.py`\n"
    out = _ev(repo, _state(base=base), text=text)
    assert out.kind == "merged"
    assert out.how == "landed"
    assert out.sha == landed


def test_a_scope_file_merely_changed_on_the_target_is_unknown(repo):
    """The tightened rule's other half: a scope path that existed at Base and
    merely changed on the target since is untied evidence - other work may
    have touched it. Unverifiable is unknown, never assumed merged."""
    _commit(repo, "src/app.py", "v0\n", "seed app")
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "branch", "directive/x", base)
    _commit(repo, "src/app.py", "v1\n", "work landed elsewhere")
    run_git(repo, "push", "-q", "origin", "main")

    text = "# P\n\n## Scope\n\n- `src/app.py`\n"
    out = _ev(repo, _state(base=base), text=text)
    assert out.kind == "unknown", out.reason
    assert "nothing ties" in out.reason


def test_a_queue_only_trailing_commit_does_not_hide_merged_work(repo):
    """A bookkeeping commit on top of merged real work: the effective tip
    peels to the real commit underneath instead of reading unmerged."""
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/x")
    _commit(repo, "src/work.py", "w\n", "the work")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge x", "directive/x")
    run_git(repo, "push", "-q", "origin", "main")
    run_git(repo, "checkout", "-q", "directive/x")
    _commit(repo, "docs/directives/note.md", "queue\n", "queue bookkeeping")
    run_git(repo, "checkout", "-q", "main")

    out = _ev(repo, _state(base=base), text=_SCOPE)
    assert out.kind == "merged", out.reason


def test_only_a_work_commit_sha_is_ever_the_measured_head(repo, monkeypatch):
    """The measured head is what already_on_main.work_commit returns, never
    the ref's bare tip and never the queue row's own bookkeeping: a docs-only
    commit on top is reduced away, and evidence() itself writes nothing - the
    Head commit row is read, not re-pointed."""
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/x")
    work = _commit(repo, "src/work.py", "w\n", "the work")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge x", "directive/x")
    run_git(repo, "push", "-q", "origin", "main")
    run_git(repo, "checkout", "-q", "directive/x")
    head = _commit(repo, "docs/directives/note.md", "queue\n", "queue bookkeeping")
    run_git(repo, "checkout", "-q", "main")

    measured = already_on_main.work_commit(repo, head, base, "",
                                           into="main", tip_on_target_ok=True)
    assert measured == work            # the bookkeeping commit is reduced away
    state = _state(base=base, head=head)
    out = _ev(repo, state)
    assert out.kind == "merged" and out.sha == work != head
    assert state.head_commit == head   # frozen state; nothing re-pointed

    # And through the service seam the file itself is untouched by the probe.
    monkeypatch.setattr(config, "WORKSPACE_ROOT", repo.parent)
    path = _directive(repo, "# P\n\n" + qb.render(_state(
        base=base, head=head)) + "\n")
    before = path.read_bytes()
    verdict = service.merge_verdict("DemoRepo", "Phase_1_Directive.md")
    assert verdict.kind == "merged" and verdict.sha == work
    assert path.read_bytes() == before
    assert store.read_state(path).head_commit == head


def test_a_merge_commit_naming_a_deleted_branch_is_text_not_evidence(repo):
    """The is_merged --grep fallback is gone: a merge commit whose message
    names a deleted branch proves nothing, and the recorded head is the only
    proof the same fixture still answers merged by."""
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/x")
    head = _commit(repo, "src/work.py", "w\n", "the work")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m",
            "Merge branch 'directive/x'", "directive/x")
    run_git(repo, "push", "-q", "origin", "main")
    run_git(repo, "branch", "-q", "-D", "directive/x")

    assert store.is_merged(repo, "directive/x", "main") is False
    # ... while the recorded head proves the same row merged on its own.
    out = _ev(repo, _state(base=base, head=head))
    assert out.kind == "merged" and out.sha == head


# --- the call sites ------------------------------------------------------------


def test_the_done_gate_writes_when_the_recorded_head_merged(repo):
    """store.update_status's Done gate: recorded head an ancestor -> the write
    lands."""
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/x")
    head = _commit(repo, "src/work.py", "w\n", "the work")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge x", "directive/x")
    run_git(repo, "push", "-q", "origin", "main")
    path = _directive(repo, "# P\n\n" + qb.render(qb.QueueState(
        "Review", "claude", "directive/x", base_commit=base,
        head_commit=head)) + "\n")

    state = store.update_status(path, repo, "Done", "Review", "robert-claude")
    assert state.status == "Done"


def test_the_done_gate_refuses_an_unmerged_recorded_head(repo):
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/x")
    head = _commit(repo, "src/work.py", "w\n", "the work")
    run_git(repo, "checkout", "-q", "main")
    path = _directive(repo, "# P\n\n" + qb.render(qb.QueueState(
        "Review", "claude", "directive/x", base_commit=base,
        head_commit=head)) + "\n")

    with pytest.raises(store.StoreError, match="not merged"):
        store.update_status(path, repo, "Done", "Review", "robert-claude")


def test_the_done_gate_refuses_an_unfetched_recorded_head(repo):
    """An unverifiable merge state refuses with the fetch instruction itself -
    never a quiet 'not merged' for a question nobody could answer."""
    path = _directive(repo, "# P\n\n" + qb.render(qb.QueueState(
        "Review", "claude", "directive/x", head_commit="f" * 40)) + "\n")

    with pytest.raises(store.StoreError, match="no local remote reaches it"):
        store.update_status(path, repo, "Done", "Review", "robert-claude")


def test_unknown_never_moves_a_row(repo):
    """On an unknown verdict the write refuses and the file keeps exactly the
    queue block it had - no status change, no head write."""
    path = _directive(repo, "# P\n\n" + qb.render(qb.QueueState(
        "Review", "claude", "directive/x", head_commit="f" * 40)) + "\n")
    before = path.read_bytes()

    with pytest.raises(store.StoreError):
        store.update_status(path, repo, "Done", "Review", "robert-claude")
    assert path.read_bytes() == before


def test_the_done_gate_names_an_unverifiable_merge_state(repo):
    """`unknown` is never today's 'not merged' text: the refusal opens with
    the 'cannot verify merge state' wrapper and carries the verdict's reason,
    so an unverifiable write can never read as proven-unmerged work."""
    path = _directive(repo, "# P\n\n" + qb.render(qb.QueueState(
        "Review", "claude", "directive/x", head_commit="f" * 40)) + "\n")
    before = path.read_bytes()

    with pytest.raises(store.StoreError, match="cannot verify merge state"):
        store.update_status(path, repo, "Done", "Review", "robert-claude")
    assert path.read_bytes() == before


def test_the_done_gate_writes_for_a_deleted_merged_branch(repo):
    """The shape the verdict exists for at this gate too: the branch ref was
    deleted after its work merged - the recorded head's ancestry still proves
    the Done write."""
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/x")
    head = _commit(repo, "src/work.py", "w\n", "the work")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge x", "directive/x")
    run_git(repo, "push", "-q", "origin", "main")
    run_git(repo, "branch", "-q", "-D", "directive/x")
    path = _directive(repo, "# P\n\n" + qb.render(qb.QueueState(
        "Review", "claude", "directive/x", base_commit=base,
        head_commit=head)) + "\n")

    state = store.update_status(path, repo, "Done", "Review", "robert-claude")
    assert state.status == "Done"


def test_the_dependency_gate_satisfies_a_deleted_merged_branch(repo, monkeypatch):
    """gates.unmet asks the verdict for a Review dep carrying a recorded Head
    commit: a branch deleted after its work merged reads `merged` on the head
    and the dependent's gate opens - the held-forever shape the live-ref
    check used to produce."""
    from directive_queue_mcp import gates

    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/dep")
    head = _commit(repo, "src/work.py", "w\n", "the work")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge dep", "directive/dep")
    run_git(repo, "push", "-q", "origin", "main")
    run_git(repo, "branch", "-q", "-D", "directive/dep")
    _directive(repo, "# Dep\n\n" + qb.render(qb.QueueState(
        "Review", "claude", "directive/dep", base_commit=base,
        head_commit=head)) + "\n", name="Dep.md")
    monkeypatch.setattr(config, "WORKSPACE_ROOT", repo.parent)

    row = SimpleNamespace(depends_on=["Dep.md"])
    held = gates.unmet("DemoRepo", row, repo.parent, file="Caller.md")
    assert held == []


# --- the service probes ---------------------------------------------------------


def _service_workspace(repo, monkeypatch):
    monkeypatch.setattr(config, "WORKSPACE_ROOT", repo.parent)


def test_landed_sha_and_merged_branch_sha_carry_the_verdict(repo, monkeypatch):
    """The probes the tick calls keep their sha contract over the verdict:
    'merged' surfaces the proving sha while unmerged AND unknown both answer
    None - the tick reads the kind through merge_verdict itself, so unknown
    is never silent."""
    _service_workspace(repo, monkeypatch)
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/x")
    head = _commit(repo, "src/work.py", "w\n", "the work")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge x", "directive/x")
    run_git(repo, "push", "-q", "origin", "main")
    run_git(repo, "branch", "-q", "-D", "directive/x")
    _directive(repo, "# P\n\n" + qb.render(qb.QueueState(
        "Blocked", "claude", "directive/x", base_commit=base,
        head_commit=head)) + "\n")

    assert service.landed_sha("DemoRepo", "Phase_1_Directive.md") == head
    verdict = service.merge_verdict("DemoRepo", "Phase_1_Directive.md")
    assert verdict.kind == "merged" and verdict.sha == head

    # The repro row: recorded head unfetchable - unknown at the verdict seam,
    # and landed_sha answers None rather than posing the refusal text as a sha
    # (the 2026-10-03 false Review flip wrote that text into the note).
    _directive(repo, "# Q\n\n" + qb.render(qb.QueueState(
        "Blocked", "claude", "directive/y", base_commit=base,
        head_commit="c" * 40)) + "\n", name="Other.md")
    assert service.landed_sha("DemoRepo", "Other.md") is None
    verdict = service.merge_verdict("DemoRepo", "Other.md")
    assert verdict is not None and verdict.kind == "unknown"
    assert "c" * 12 in verdict.reason
    assert service.merged_branch_sha("DemoRepo", "Other.md") is None  # not In progress


def test_the_loop_package_never_imports_this_module():
    """The architecture ratchet pins the package-level edge; the submodule
    rule - merge_evidence is imported inside directive_queue_mcp only, and
    agentflow_loop consumes the verdict through service.merge_verdict's
    object - is pinned here."""
    import re

    loop_src = (Path(__file__).resolve().parents[3]
                / "packages" / "loop" / "agentflow_loop")
    importing = re.compile(r"\b(?:import|from)\b[^\n]*\bmerge_evidence\b")
    offenders = [str(p) for p in loop_src.rglob("*.py")
                 if importing.search(p.read_text(encoding="utf-8"))]
    assert offenders == []


# --- mark_done: "the branch tip is a main commit" is merged evidence ----------
#
# Verify_Lane_Skip_Merged_And_Backoff item 3: a PR merged with a MERGE COMMIT
# whose merged head was published onto the branch ref (safe_merge) leaves the
# ref ON main's first-parent chain; mark_done read that as "never diverged".

_NOSCOPE = "# P\n\nno scope declared\n"
_NEVER_DIVERGED = ("branch directive/x never diverged from main (its tip is a "
                   "main commit) - no work to mark Done")


def _merge_commit_tip_row(repo, monkeypatch, status):
    """Work on directive/x, --no-ff merged into main, then the branch ref moved
    onto the merge commit itself - the row carrying the Head commit the
    -> Review write records, since the bare tip can no longer attribute the
    merge's second parent to this row. The scope file is seeded before Base
    so the verdict's attribution arm (a scope-touching target commit the
    recorded head accounts for) is what ties the landing, not "created since
    Base". Returns (directive path, merge sha, head sha)."""
    _service_workspace(repo, monkeypatch)
    monkeypatch.setattr(config, "commit_status_enabled", lambda env=None: False)
    _commit(repo, "src/work.py", "v0\n", "seed the scope file")
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/x")
    head = _commit(repo, "src/work.py", "w\n", "the work")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge x", "directive/x")
    run_git(repo, "push", "-q", "origin", "main")
    merge = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "branch", "-q", "-f", "directive/x", merge)
    _commit(repo, "src/later.py", "l\n", "main moves on")
    run_git(repo, "push", "-q", "origin", "main")
    path = _directive(repo, _SCOPE + "\n" + qb.render(qb.QueueState(
        status, "claude", "directive/x", base_commit=base,
        head_commit=head)) + "\n")
    return path, merge, head


@pytest.mark.parametrize("status", ["Review", "Blocked"])
def test_mark_done_closes_a_review_or_blocked_row_whose_tip_is_the_merge_commit(
        repo, monkeypatch, status):
    """The tip alone no longer carries the close - an unattributable merge
    keeps the refusal - but the row's recorded Head commit still proves it:
    the scope-file verdict ties the merge's second parent to that head."""
    path, _, head = _merge_commit_tip_row(repo, monkeypatch, status)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md",
                            actor="robert-claude")
    assert out.get("status") == "Done", out
    state = store.read_state(path)
    assert state.status == "Done"
    assert f"already merged at {head}" in state.log[-1]


def test_mark_done_still_refuses_a_row_in_any_other_status(repo, monkeypatch):
    """Only Review/Blocked rows may use the evidence: the status gate stands."""
    path, _, _ = _merge_commit_tip_row(repo, monkeypatch, "Approved")
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md",
                            actor="robert-claude")
    assert out == {"error": "only a Review or Blocked directive can be marked "
                            "Done; it is Approved"}
    assert store.read_state(path).status == "Approved"


def test_mark_done_keeps_the_refusal_for_a_ref_parked_on_an_old_main_commit(
        repo, monkeypatch):
    """No recorded work: the ref merely equals an old main commit."""
    _service_workspace(repo, monkeypatch)
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "branch", "directive/x", base)
    _commit(repo, "src/other.py", "o\n", "unrelated main work")
    run_git(repo, "push", "-q", "origin", "main")
    path = _directive(repo, _NOSCOPE + "\n" + qb.render(qb.QueueState(
        "Review", "claude", "directive/x", base_commit=base)) + "\n")
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md",
                            actor="robert-claude")
    assert out == {"error": _NEVER_DIVERGED}
    assert store.read_state(path).status == "Review"


def test_merged_tip_is_false_for_a_bookkeeping_only_merge_and_on_git_failure(
        repo, monkeypatch):
    _service_workspace(repo, monkeypatch)
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/x")
    _commit(repo, "docs/directives/q.md", "b\n", "queue bookkeeping")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge q", "directive/x")
    tip = run_git(repo, "rev-parse", "main").strip()
    state = _state(base=base, status="Review")
    assert merge_evidence.merged_tip(repo, state, tip, None, "main",
                                     text=_SCOPE) is False
    assert merge_evidence.merged_tip(repo / "nope", state, tip, None, "main",
                                     text=_SCOPE) is False


def test_merged_tip_unit_edges(repo):
    """The helper's own gates, kept pure: an off-chain work tip (the Tower's
    574b75fe shape - the work commit itself, on main only under the merge's
    second parent) counts only while it carries measured work; a sha the
    target never saw is False; a tip parked exactly at Base is False; a
    failing checkout is False - never a close on doubt."""
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/x")
    work = _commit(repo, "src/work.py", "w\n", "the work")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge x", "directive/x")
    merge = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "push", "-q", "origin", "main")
    review = _state(base=base, status="Review")

    # the work commit under the merge's second parent - off main's chain
    assert merge_evidence.merged_tip(repo, review, work, work, "main",
                                     text=_SCOPE) is True
    assert merge_evidence.merged_tip(repo, review, work, None, "main",
                                     text=_SCOPE) is False
    # on the chain: the merge commit itself proves via its second parent
    assert merge_evidence.merged_tip(repo, review, merge, None, "main",
                                     text=_SCOPE) is True
    # unscoped: the identical git shape can never attribute tip^2's work
    assert merge_evidence.merged_tip(repo, review, merge, None, "main",
                                     text=_NOSCOPE) is False
    # status gate: the identical git shape on a Queued row is refused
    assert merge_evidence.merged_tip(repo, _state(base=base, status="Queued"),
                                     merge, None, "main",
                                     text=_SCOPE) is False
    # a sha the target never saw is not a main commit at all
    stray = _commit(repo, "src/stray.py", "s\n", "never pushed")
    assert merge_evidence.merged_tip(repo, review, stray, stray, "main",
                                     text=_SCOPE) is False
    # parked exactly at Base
    assert merge_evidence.merged_tip(repo, review, base, None, "main",
                                     text=_SCOPE) is False
    # a failing checkout answers False
    assert merge_evidence.merged_tip(repo / "nope", review, merge, None,
                                     "main", text=_SCOPE) is False


def test_merged_tip_ties_the_merge_side_to_the_recorded_head(repo):
    """The recorded-head tie: a merge commit's second parent is only this
    row's evidence when the row's recorded Head commit is an ancestor of (or
    equal to) that merged-in side. A recorded head that never entered the
    merge - even with scope declared - keeps the refusal."""
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/x")
    work = _commit(repo, "src/work.py", "w\n", "the work")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge x", "directive/x")
    merge = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "push", "-q", "origin", "main")
    # The branch moved on after the merge - the recorded head is a commit the
    # merge never carried.
    run_git(repo, "checkout", "-q", "directive/x")
    later = _commit(repo, "src/later.py", "l\n", "post-merge work")
    run_git(repo, "checkout", "-q", "main")

    assert merge_evidence.merged_tip(
        repo, _state(base=base, head=work, status="Review"), merge, None,
        "main", text=_SCOPE) is True
    assert merge_evidence.merged_tip(
        repo, _state(base=base, head=later, status="Review"), merge, None,
        "main", text=_SCOPE) is False


@pytest.mark.parametrize("status", ["Review", "Blocked"])
@pytest.mark.parametrize("text", ["scope", "unscoped"])
def test_mark_done_refuses_a_ref_on_an_unrelated_merge_commit(
        repo, monkeypatch, status, text):
    """The reviewed blocker: the branch ref pointing at ANOTHER merge's
    commit - or a ref synced to main's tip - is never this row's evidence,
    since the merge's second parent carries someone else's work. Scoped or
    unscoped, the never-diverged refusal stands byte-for-byte."""
    _service_workspace(repo, monkeypatch)
    monkeypatch.setattr(config, "commit_status_enabled", lambda env=None: False)
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "other/pr")
    _commit(repo, "src/other.py", "o\n", "unrelated work")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge other/pr", "other/pr")
    merge = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "push", "-q", "origin", "main")
    # The row's branch ref sits on that foreign merge commit.
    run_git(repo, "branch", "-q", "-f", "directive/x", merge)
    _commit(repo, "src/later.py", "l\n", "main moves on")
    run_git(repo, "push", "-q", "origin", "main")
    path = _directive(repo, (_SCOPE if text == "scope" else _NOSCOPE)
                      + "\n" + qb.render(qb.QueueState(
                          status, "claude", "directive/x",
                          base_commit=base)) + "\n")

    out = service.mark_done("DemoRepo", "Phase_1_Directive.md",
                            actor="robert-claude")
    assert out == {"error": _NEVER_DIVERGED}
    assert store.read_state(path).status == status
