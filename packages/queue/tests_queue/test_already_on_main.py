"""already_on_main.verdict — the scope-aware landing proof for rows whose work
reached the merge target without their branch (2026-09-30: four directives sat
Blocked for a day although their work was on origin/main, and mark_done
dead-ended on "never diverged from main").

Two shapes prove a landing: `merged` - the branch's real work is an ancestor of
the target even under a trailing queue-only commit - and `already_on_main` -
the branch has no non-queue commit past Base (or no branch at all) but the
directive's scope files changed on the target since Base. Ancestry alone is
never proof: a branch still sitting at Base is trivially an ancestor of main,
which is the exact false positive this module must not repeat.

Fixtures are temp repos only (the `repo` conftest fixture builds one with a
bare file:// origin on main); no real queue row is touched.
"""

from directive_queue_mcp import already_on_main as am
from directive_queue_mcp import queue_block as qb

from tests_queue.conftest import run_git


def _commit(repo, relpath, content, msg):
    path = repo / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    run_git(repo, "add", "--", relpath)
    run_git(repo, "commit", "-q", "-m", msg)
    return run_git(repo, "rev-parse", "HEAD").strip()


def _state(branch="directive/demo", base=None, head=None, status="Blocked"):
    return qb.QueueState(status, "claude", branch, base_commit=base,
                         head_commit=head)


def _scope_text(*paths):
    """A directive declaring its scope the `## Scope` way."""
    return "# P\n\n## Scope\n\n" + "".join(f"- `{p}`\n" for p in paths)


def _base_with_scope_file(repo):
    """Commit src/app.py on main; return main's sha as the Base commit."""
    _commit(repo, "src/app.py", "v0\n", "seed app")
    return run_git(repo, "rev-parse", "main").strip()


# --- effective_tip ------------------------------------------------------------


def test_effective_tip_walks_past_a_trailing_queue_commit(repo):
    """Demo_Importer_T5's shape: real scope work, then a docs/directives-only
    bookkeeping commit on top - the effective tip is the real commit."""
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    work = _commit(repo, "w.txt", "x\n", "real work")
    _commit(repo, "docs/directives/queue.md", "bookkeeping\n", "queue note")
    run_git(repo, "checkout", "-q", "main")
    text = "# P\n\n<!-- scope: w.txt -->\n"
    assert am.effective_tip(repo, "directive/demo", base, text) == work


def test_effective_tip_is_none_with_only_queue_commits(repo):
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    _commit(repo, "docs/directives/queue.md", "bookkeeping\n", "queue note")
    run_git(repo, "checkout", "-q", "main")
    text = "# P\n\n<!-- scope: w.txt -->\n"
    assert am.effective_tip(repo, "directive/demo", base, text) is None
    assert am.effective_tip(repo, "directive/demo", None, text) is None


def test_effective_tip_never_counts_a_docs_only_commit(repo):
    """Scope-strict: a commit touching only docs/ is bookkeeping, never work -
    the 2026-10-04 coverage-report false positive's own shape."""
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    _commit(repo, "docs/coverage/queue.md", "cov\n", "coverage report")
    run_git(repo, "checkout", "-q", "main")
    text = "# P\n\n<!-- scope: src/app.py -->\n"
    assert am.effective_tip(repo, "directive/demo", base, text) is None


def test_effective_tip_ignores_main_side_commits_after_a_merge(repo):
    """Branch-owned only: a branch that merged main into itself cannot lend
    main's commits to its own tip - first-parent and off the target's chain."""
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    work = _commit(repo, "w.txt", "x\n", "branch work")
    run_git(repo, "checkout", "-q", "main")
    _commit(repo, "m.txt", "y\n", "main moved")
    run_git(repo, "push", "-q", "origin", "main")
    run_git(repo, "checkout", "-q", "directive/demo")
    run_git(repo, "merge", "-q", "--no-edit", "main")
    run_git(repo, "checkout", "-q", "main")
    text = "# P\n\n<!-- scope: w.txt -->\n"
    assert am.effective_tip(repo, "directive/demo", base, text,
                            into="main") == work


# --- scope parsing ------------------------------------------------------------


def test_scope_paths_prefers_the_marker(repo):
    text = "# P\n\n<!-- scope: src/**; docs/x.md -->\n\n## Scope\n\n- `other.py`\n"
    assert am.scope_paths(text) == ["src/**", "docs/x.md"]


def test_scope_paths_falls_back_to_the_scope_section(repo):
    text = ("# P\n\n## Notes\n\n- `docs/ignored.md` is mentioned here\n\n"
            "## Scope\n\n- `src/app.py` and `lib/util.py:12`\n\n"
            "## Done when\n\n- `docs/ignored2.md` no longer counts\n")
    assert am.scope_paths(text) == ["src/app.py", "lib/util.py"]


def test_scope_paths_is_empty_without_scope(repo):
    assert am.scope_paths("# P\n\nJust prose, no section.\n") == []
    fenced = "# P\n\n```\n<!-- scope: src/** -->\n```\n"
    assert am.scope_paths(fenced) == []   # a marker inside a fence declares nothing


# --- verdict: merged ----------------------------------------------------------


def test_verdict_merged_when_real_work_merged_under_a_queue_commit(repo):
    """The T5 close path: merged real work + trailing queue-only commit."""
    base = _base_with_scope_file(repo)
    run_git(repo, "checkout", "-q", "-b", "directive/demo", base)
    work = _commit(repo, "src/app.py", "v1\n", "scope work")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge demo", "directive/demo")
    run_git(repo, "push", "-q", "origin", "main")
    run_git(repo, "checkout", "-q", "directive/demo")
    _commit(repo, "docs/directives/note.md", "queue\n", "queue bookkeeping")
    run_git(repo, "checkout", "-q", "main")

    out = am.verdict(repo, _state(base=base), "main", None, _scope_text("src/app.py"))
    assert out.kind == "merged"
    assert out.sha == work


def test_verdict_none_when_the_branchs_real_work_is_unmerged(repo):
    """A real commit on the branch that never merged is still a refusal - the
    scope files landing elsewhere does not rescue the branch's own work."""
    base = _base_with_scope_file(repo)
    run_git(repo, "checkout", "-q", "-b", "directive/demo", base)
    _commit(repo, "src/app.py", "v1\n", "scope work")
    run_git(repo, "checkout", "-q", "main")

    out = am.verdict(repo, _state(base=base), "main", None, _scope_text("src/app.py"))
    assert out.kind == "none"


# --- verdict: already_on_main -------------------------------------------------


def test_verdict_already_on_main_when_the_scope_landed_at_base(repo):
    """The branch sits at Base while the scope file was CREATED on origin/main
    under other work - the row lost track, not the work."""
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "branch", "directive/demo", base)          # never worked on
    landed = _commit(repo, "src/app.py", "v1\n", "scope file landed elsewhere")
    run_git(repo, "push", "-q", "origin", "main")

    out = am.verdict(repo, _state(base=base), "main", None, _scope_text("src/app.py"))
    assert out.kind == "already_on_main"
    assert out.sha == landed


def test_verdict_already_on_main_needs_no_branch_at_all(repo):
    base = run_git(repo, "rev-parse", "main").strip()
    landed = _commit(repo, "src/app.py", "v1\n", "scope file landed elsewhere")
    run_git(repo, "push", "-q", "origin", "main")

    out = am.verdict(repo, _state(branch=None, base=base), "main", None,
                     _scope_text("src/app.py"))
    assert out.kind == "already_on_main"
    assert out.sha == landed


def test_verdict_already_on_main_after_the_branch_was_deleted(repo):
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "branch", "directive/demo", base)
    run_git(repo, "branch", "-q", "-D", "directive/demo")    # ref is gone
    landed = _commit(repo, "src/app.py", "v1\n", "scope file landed elsewhere")
    run_git(repo, "push", "-q", "origin", "main")

    out = am.verdict(repo, _state(base=base), "main", None, _scope_text("src/app.py"))
    assert out.kind == "already_on_main"
    assert out.sha == landed


def test_verdict_none_when_unrelated_work_touched_the_scope_file(repo):
    """The Fix_Queue_Block_Ratchet false positive: ref == Base, the scope file
    is a pre-existing file, and ANOTHER branch's merge touched it on main - a
    shared file changed by other work is not this row's work."""
    base = _base_with_scope_file(repo)
    run_git(repo, "branch", "directive/demo", base)
    run_git(repo, "checkout", "-q", "-b", "other", base)
    _commit(repo, "src/app.py", "v1\n", "someone else's scope-file change")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge other", "other")
    run_git(repo, "push", "-q", "origin", "main")

    out = am.verdict(repo, _state(base=base), "main", None, _scope_text("src/app.py"))
    assert out.kind == "none"
    assert "nothing ties the change to this row" in out.reason


def test_verdict_already_on_main_via_the_recorded_head(repo):
    """The attribution proof: a shared scope file's change on the target does
    prove a landing when the recorded Head's own first-parent history carries
    that work - the merge folded the branch's scope commit in, the ref is
    gone, and the Head row names that commit."""
    base = _base_with_scope_file(repo)
    run_git(repo, "checkout", "-q", "-b", "directive/demo", base)
    work = _commit(repo, "src/app.py", "v1\n", "scope work")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge demo", "directive/demo")
    run_git(repo, "push", "-q", "origin", "main")
    run_git(repo, "branch", "-q", "-D", "directive/demo")

    out = am.verdict(repo, _state(base=base, head=work), "main", None,
                     _scope_text("src/app.py"))
    assert out.kind == "already_on_main"
    assert out.sha == work


def test_verdict_none_at_base_when_the_scope_never_moved(repo):
    """The refusal this module exists to preserve: a branch at Base whose scope
    files are untouched is 'never diverged', not a landing."""
    base = _base_with_scope_file(repo)
    run_git(repo, "branch", "directive/demo", base)
    run_git(repo, "push", "-q", "origin", "main")

    out = am.verdict(repo, _state(base=base), "main", None, _scope_text("src/app.py"))
    assert out.kind == "none"


def test_verdict_none_on_a_partial_landing(repo):
    """Two scope files, only one moved on the target - partial proof fails
    closed, a scope that cannot be fully accounted for proves nothing."""
    base = _base_with_scope_file(repo)
    _commit(repo, "src/other.py", "o0\n", "seed other")
    run_git(repo, "push", "-q", "origin", "main")
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "branch", "directive/demo", base)
    _commit(repo, "src/app.py", "v1\n", "only half landed")
    run_git(repo, "push", "-q", "origin", "main")

    out = am.verdict(repo, _state(base=base), "main", None,
                     _scope_text("src/app.py", "src/other.py"))
    assert out.kind == "none"


def test_verdict_none_without_scope_or_base(repo):
    base = _base_with_scope_file(repo)
    _commit(repo, "src/app.py", "v1\n", "landed")
    run_git(repo, "push", "-q", "origin", "main")

    # No scope declared anywhere: nothing to prove a landing against.
    out = am.verdict(repo, _state(base=base), "main", None, "# P\n\nno scope\n")
    assert out.kind == "none"
    # No Base commit: the range cannot even be measured.
    out = am.verdict(repo, _state(base=None), "main", None, _scope_text("src/app.py"))
    assert out.kind == "none"


def test_verdict_scope_globs_cover_new_files(repo):
    """A `src/**` marker glob proves a landing for a file created inside it."""
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "branch", "directive/demo", base)
    landed = _commit(repo, "src/new/feature.py", "new\n", "created under scope")
    run_git(repo, "push", "-q", "origin", "main")

    text = "# P\n\n<!-- scope: src/** -->\n"
    out = am.verdict(repo, _state(base=base), "main", None, text)
    assert out.kind == "already_on_main"
    assert out.sha == landed


def test_verdict_none_for_a_missing_scope_file(repo):
    """A scope path the target does not carry cannot have landed there."""
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "branch", "directive/demo", base)
    _commit(repo, "src/app.py", "v1\n", "unrelated work")
    run_git(repo, "push", "-q", "origin", "main")

    out = am.verdict(repo, _state(base=base), "main", None,
                     _scope_text("src/missing.py"))
    assert out.kind == "none"


# --- verdict: squash_merged ---------------------------------------------------
#
# 2026-10-01: five Review rows (Already_On_Main_Autodone, Context_Subagent_Caps,
# Free_Model_Quota_Gate, Ratchet_Preflight_Lint, TUI_PR_Pane) merged by squash
# PR: the branch's commits are never ancestors of main, so ancestry alone
# refused them. Containment (merge-tree adds nothing) proves them instead.


def _squash_branch(repo, files):
    """Base on main, then directive/demo carrying two commits that write
    `files` ({path: content}); returns (base, branch_tip). Leaves main checked
    out and unchanged."""
    base = _base_with_scope_file(repo)
    run_git(repo, "push", "-q", "origin", "main")
    run_git(repo, "checkout", "-q", "-b", "directive/demo", base)
    tip = None
    for path, content in files.items():
        tip = _commit(repo, path, content, f"work on {path}")
    run_git(repo, "checkout", "-q", "main")
    return base, tip


def _squash_onto_main(repo, files, msg="squash PR"):
    """What GitHub's squash merge leaves: one new commit on main carrying the
    same changes, unrelated to the branch's commits by ancestry."""
    for path, content in files.items():
        p = repo / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        run_git(repo, "add", "--", path)
    run_git(repo, "commit", "-q", "-m", msg)
    run_git(repo, "push", "-q", "origin", "main")
    return run_git(repo, "rev-parse", "main").strip()


_WORK = {"src/app.py": "v1\n", "src/extra.py": "extra\n"}


def test_verdict_squash_merged_proves_containment(repo):
    base, tip = _squash_branch(repo, _WORK)
    squashed = _squash_onto_main(repo, _WORK)
    later = _commit(repo, "unrelated.txt", "u\n", "later work on main")
    run_git(repo, "push", "-q", "origin", "main")
    # Ancestry is exactly what a squash breaks.
    assert tip not in run_git(repo, "rev-list", "main").split()

    out = am.verdict(repo, _state(base=base), "main", None, _scope_text("src/app.py"))
    assert out.kind == "squash_merged", out
    assert out.kind in am.PROVING
    assert out.sha == later            # the target tip, a commit ON main
    assert squashed in run_git(repo, "rev-list", "main").split()
    assert am.contained(repo, tip, "main", None) == later


def test_verdict_none_when_a_squash_was_later_reverted(repo):
    """Main reverted the squash: merging the branch would re-add the work, the
    tree differs, and nothing is proven."""
    base, _ = _squash_branch(repo, _WORK)
    _squash_onto_main(repo, _WORK)
    run_git(repo, "revert", "--no-edit", "HEAD")
    run_git(repo, "push", "-q", "origin", "main")

    out = am.verdict(repo, _state(base=base), "main", None, _scope_text("src/app.py"))
    assert out.kind == "none", out


def test_verdict_none_on_a_partial_squash(repo):
    """Only some of the branch's changes reached main - not contained. The
    scope names both files: under the scope-strict measure the newest scope
    commit is the one carrying src/extra.py, which main never got."""
    base, _ = _squash_branch(repo, _WORK)
    _squash_onto_main(repo, {"src/app.py": "v1\n"})

    out = am.verdict(repo, _state(base=base), "main", None,
                     _scope_text("src/app.py", "src/extra.py"))
    assert out.kind == "none", out


def test_verdict_none_when_the_branch_conflicts_with_main(repo):
    """Main changed the same lines differently - merge-tree conflicts, none."""
    base, _ = _squash_branch(repo, _WORK)
    _squash_onto_main(repo, {"src/app.py": "other\n", "src/extra.py": "extra\n"})

    out = am.verdict(repo, _state(base=base), "main", None, _scope_text("src/app.py"))
    assert out.kind == "none", out


def test_verdict_plain_merge_still_proves_by_ancestry(repo):
    """The cheaper ancestry path runs first: a real merge stays `merged` at the
    branch's own tip, never squash_merged. The scope names both files the
    branch touched, so the scope-strict measure's effective tip IS the tip."""
    base, tip = _squash_branch(repo, _WORK)
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge demo", "directive/demo")
    run_git(repo, "push", "-q", "origin", "main")

    out = am.verdict(repo, _state(base=base), "main", None,
                     _scope_text("src/app.py", "src/extra.py"))
    assert out.kind == "merged"
    assert out.sha == tip


def test_verdict_none_for_a_branch_whose_commits_cancel_out(repo):
    """Work that a later branch commit undid is trivially 'contained' - with
    no net change past Base there is nothing to prove."""
    base = _base_with_scope_file(repo)
    run_git(repo, "push", "-q", "origin", "main")
    run_git(repo, "checkout", "-q", "-b", "directive/demo", base)
    _commit(repo, "src/app.py", "v1\n", "work")
    _commit(repo, "src/app.py", "v0\n", "undo")
    run_git(repo, "checkout", "-q", "main")
    _commit(repo, "unrelated.txt", "u\n", "main moves on")
    run_git(repo, "push", "-q", "origin", "main")

    out = am.verdict(repo, _state(base=base), "main", None, "# P\n\nno scope\n")
    assert out.kind == "none", out


def test_verdict_never_raises_on_git_garbage(repo):
    """A corrupt Base sha (or any git failure) is a `none` answer, not an
    exception - the probe lives inside queue maintenance, which must not die."""
    out = am.verdict(repo, _state(base="0" * 40), "main", None,
                     _scope_text("src/app.py"))
    assert out.kind == "none"


# --- the 2026-10-04 false positives -------------------------------------------
#
# Two Review rows closed as `Review -> Done - already merged at <sha>` where
# <sha> was a docs/coverage-only commit on main that merely mentioned the
# directive filename. Neither feature ever landed. Every branch shape must
# answer `none` now.


_SCOPE_MAILBOX_HUB = "packages/queue/directive_queue_mcp/mailbox_hub.py"


def _docs_coverage_main(repo):
    """Main gains a NON-merge commit adding only docs/coverage/queue.md whose
    message names Async_Mailbox_Hub_Directive.md; returns the docs sha."""
    sha = _commit(repo, "docs/coverage/queue.md", "coverage\n",
                  "coverage report for Async_Mailbox_Hub_Directive.md")
    run_git(repo, "push", "-q", "origin", "main")
    return sha


def test_docs_coverage_commit_proves_nothing_when_the_ref_is_gone(repo):
    base = run_git(repo, "rev-parse", "main").strip()
    _docs_coverage_main(repo)
    text = _scope_text(_SCOPE_MAILBOX_HUB)
    out = am.verdict(repo, _state(base=base), "main", None, text)
    assert out.kind == "none", out


def test_docs_coverage_commit_proves_nothing_when_the_ref_is_at_base(repo):
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "branch", "directive/demo", base)
    _docs_coverage_main(repo)
    text = _scope_text(_SCOPE_MAILBOX_HUB)
    out = am.verdict(repo, _state(base=base), "main", None, text)
    assert out.kind == "none", out
    assert am.effective_tip(repo, "directive/demo", base, text,
                            into="main") is None


# --- docs-only work (2026-10-10) ----------------------------------------------
#
# Two merged directives refused mark_done with "never diverged from main":
# their one commit touched exactly the docs/ files their scope declared, and
# _work_diff dropped every docs/ path before the scope match, so no commit
# could ever read as work. A docs/ path the scope names is work now;
# docs/directives/ stays queue bookkeeping and never counts, scope or not.


def test_verdict_merged_for_a_docs_only_commit_the_scope_names(repo):
    """The PhantomArbiter stale-docs sweep's own shape: the scope names three
    docs files, the branch's one commit changes exactly those, and it lands
    by merge commit - the work sha is that commit, the verdict merged."""
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    for p in ("docs/DIRECTION.md", "docs/ROADMAP.md", "docs/state/current.md"):
        f = repo / p
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("refresh\n", encoding="utf-8")
    run_git(repo, "add", "docs")
    run_git(repo, "commit", "-q", "-m", "docs refresh")
    work = run_git(repo, "rev-parse", "HEAD").strip()
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge demo", "directive/demo")
    run_git(repo, "push", "-q", "origin", "main")
    text = ("# P\n\n<!-- scope: docs/DIRECTION.md; docs/ROADMAP.md; "
            "docs/state/current.md -->\n")
    assert am.effective_tip(repo, "directive/demo", base, text,
                            into="main") == work
    out = am.verdict(repo, _state(base=base), "main", None, text)
    assert out.kind == "merged"
    assert out.sha == work


def test_effective_tip_never_counts_docs_directives_scoped_or_not(repo):
    """Queue bookkeeping is never work: docs/directives/ stays excluded even
    when a scope glob like docs/** would match it - or the scope names the
    bookkeeping file outright."""
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    _commit(repo, "docs/directives/queue.md", "bookkeeping\n", "queue note")
    run_git(repo, "checkout", "-q", "main")
    for text in ("# P\n\n<!-- scope: docs/** -->\n",
                 "# P\n\n<!-- scope: docs/directives/queue.md -->\n"):
        assert am.effective_tip(repo, "directive/demo", base, text) is None
    # And with no scope declared at all it is still not work.
    assert am.work_commit(repo, "directive/demo", base,
                          "# P\n\nno scope\n") is None


def test_work_commit_without_scope_still_ignores_all_of_docs(repo):
    """The no-scope fallback is unchanged: with nothing declared a commit
    touching only docs/ is never work; a change outside docs/ still is."""
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    _commit(repo, "docs/notes/x.md", "note\n", "docs only")
    run_git(repo, "checkout", "-q", "main")
    assert am.work_commit(repo, "directive/demo", base,
                          "# P\n\nno scope\n") is None
    run_git(repo, "checkout", "-q", "directive/demo")
    work = _commit(repo, "w.txt", "x\n", "real work")
    run_git(repo, "checkout", "-q", "main")
    assert am.work_commit(repo, "directive/demo", base,
                          "# P\n\nno scope\n") == work


def test_docs_coverage_commit_proves_nothing_when_the_ref_is_the_docs_commit(repo):
    base = run_git(repo, "rev-parse", "main").strip()
    docs = _docs_coverage_main(repo)
    run_git(repo, "branch", "directive/demo", docs)     # ref parked at a main commit
    text = _scope_text(_SCOPE_MAILBOX_HUB)
    out = am.verdict(repo, _state(base=base), "main", None, text)
    assert out.kind == "none", out
    assert am.effective_tip(repo, "directive/demo", base, text,
                            into="main") is None


def test_verdict_none_for_a_ref_parked_at_a_docs_notes_commit(repo):
    """The Decision_Telemetry shape: the ref is a main commit far past an old
    Base, and main's only non-queue movement since is docs/notes/x.md - docs/
    is never work, so the parked ref lends main's commits to nothing."""
    base = run_git(repo, "rev-parse", "main").strip()
    notes = _commit(repo, "docs/notes/x.md", "n\n", "note")
    run_git(repo, "push", "-q", "origin", "main")
    run_git(repo, "branch", "directive/demo", notes)

    text = _scope_text("src/app.py")
    out = am.verdict(repo, _state(base=base), "main", None, text)
    assert out.kind == "none", out
    assert am.effective_tip(repo, "directive/demo", base, text,
                            into="main") is None


def test_verdict_none_when_a_merge_lends_main_side_commits(repo):
    """The Silver_D1 shape: an unmerged branch carries one real scoped commit,
    then merges main in - main's side of the merge must never answer as the
    branch's work (first-parent only, and merges diff empty anyway)."""
    base = _base_with_scope_file(repo)
    run_git(repo, "checkout", "-q", "-b", "directive/demo", base)
    work = _commit(repo, "src/app.py", "v1\n", "scope work")
    run_git(repo, "checkout", "-q", "main")
    main_newer = _commit(repo, "src/other.py", "o\n", "newer work on main")
    run_git(repo, "push", "-q", "origin", "main")
    run_git(repo, "checkout", "-q", "directive/demo")
    run_git(repo, "merge", "-q", "--no-edit", "main")
    run_git(repo, "checkout", "-q", "main")

    text = _scope_text("src/app.py")
    out = am.verdict(repo, _state(base=base), "main", None, text)
    assert out.kind == "none", out
    assert out.sha != main_newer
    assert am.effective_tip(repo, "directive/demo", base, text,
                            into="main") == work


# --- shorthand scope paths (2026-11-08) ---------------------------------------
#
# Viewer_UX_V1 and Status_Care on PokeAgent merged cleanly and still refused
# mark_done with "never diverged": their `## Scope` literals (viewer/health.py,
# explorer/status_care.py) were shorthand for nested files like
# src/pokeagent/viewer/health.py, which no changed path ever equalled. A literal
# now also matches a touched file carrying it as a path-component tail - but
# only when exactly one touched file does.


def test_work_commit_resolves_a_unique_shorthand_scope(repo):
    """The Viewer_UX_V1 shape: scope `viewer/health.py`, one branch commit
    touching src/pokeagent/viewer/health.py - the unique tail resolves it."""
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    work = _commit(repo, "src/pokeagent/viewer/health.py", "h\n", "viewer work")
    run_git(repo, "checkout", "-q", "main")
    text = _scope_text("viewer/health.py")
    assert am.work_commit(repo, "directive/demo", base, text) == work
    match = am.classify_scope(
        ["viewer/health.py"],
        {"src/pokeagent/viewer/health.py"})["viewer/health.py"]
    assert match.kind == "shorthand"
    assert match.files == ("src/pokeagent/viewer/health.py",)


def test_verdict_merged_for_a_shorthand_scope(repo):
    """The PokeAgent close end to end: shorthand scope + the nested work file
    + a merge commit answers merged at the work commit, never a refusal."""
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    work = _commit(repo, "src/pokeagent/viewer/health.py", "h\n", "viewer work")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge demo", "directive/demo")
    run_git(repo, "push", "-q", "origin", "main")

    out = am.verdict(repo, _state(base=base), "main", None,
                     _scope_text("viewer/health.py"))
    assert out.kind == "merged"
    assert out.sha == work


def test_an_ambiguous_shorthand_matches_nothing(repo):
    """Two touched files carry the same tail: the shorthand resolves to
    nothing - no work commit - and the classification reports the tie."""
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    _commit(repo, "src/a/viewer/health.py", "a\n", "a side")
    _commit(repo, "src/b/viewer/health.py", "b\n", "b side")
    run_git(repo, "checkout", "-q", "main")
    text = _scope_text("viewer/health.py")
    assert am.work_commit(repo, "directive/demo", base, text) is None
    match = am.classify_scope(
        ["viewer/health.py"],
        {"src/a/viewer/health.py", "src/b/viewer/health.py"})["viewer/health.py"]
    assert match.kind == "ambiguous"
    assert match.files == ("src/a/viewer/health.py", "src/b/viewer/health.py")


def test_a_shorthand_needs_a_path_component_boundary(repo):
    """`health.py` must not reach `src/x_health.py` - the tail is a path-
    component boundary, never a bare basename or substring."""
    match = am.classify_scope(["health.py"], {"src/x_health.py"})["health.py"]
    assert match.kind == "none"
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    _commit(repo, "src/x_health.py", "x\n", "near-miss name")
    run_git(repo, "checkout", "-q", "main")
    # A bare filename literal lives only in the marker: the `## Scope`
    # section's path extraction requires a path separator.
    text = "# P\n\n<!-- scope: health.py -->\n"
    assert am.work_commit(repo, "directive/demo", base, text) is None


def test_exact_and_directory_scope_matching_are_unchanged(repo):
    """A full path and a directory prefix classify `exact` and match as
    before - the shorthand rule only ever adds a match."""
    match = am.classify_scope(
        ["src/viewer/health.py"],
        {"src/viewer/health.py"})["src/viewer/health.py"]
    assert match.kind == "exact"
    match = am.classify_scope(
        ["src/viewer"], {"src/viewer/health.py"})["src/viewer"]
    assert match.kind == "exact"
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    work = _commit(repo, "src/viewer/health.py", "h\n", "viewer work")
    run_git(repo, "checkout", "-q", "main")
    # A directory scope literal lives only in the marker: the `## Scope`
    # section's path extraction requires a file extension.
    text = "# P\n\n<!-- scope: src/viewer -->\n"
    assert am.work_commit(repo, "directive/demo", base, text) == work
