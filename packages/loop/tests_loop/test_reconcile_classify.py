"""Main_Reconcile_Classifier_Directive: pure classify() + plan() for
local/canonical/mirror main.

Covers the directive's §3 test list: every Relation, the queue-only vs real
boundary (packages/x.py is real, docs/directives/A.md is queue, a merge is
real), patch_in_other commits ignored whatever their paths, a dirty tree
blocking ff and merge but not push_mirror, the locked / wrong-branch /
canonical-None refusals, diverged-real on canonical stopping mirror actions,
plan() determinism, and no Action.kind outside the contracted set. No git is
involved anywhere - every fact is constructed in the test.
"""

import pytest

from agentflow_loop import reconcile_classify as rc


QUEUE = ("docs/directives/A.md",)
COVERAGE = ("docs/coverage/x.json",)
STATUS = ("STATUS.md",)
REAL = ("packages/x.py",)


def commit(sha, *paths, is_merge=False, patch_in_other=False, subject=None):
    return rc.SideCommit(sha=sha, subject=subject or f"subject of {sha}",
                         paths=tuple(paths), is_merge=is_merge,
                         patch_in_other=patch_in_other)


def remote(name="origin", ahead=0, behind=0, remote_only=(), local_only=(),
           published=()):
    return rc.RemoteFacts(
        name=name, ahead=ahead, behind=behind,
        remote_only=tuple(remote_only), local_only=tuple(local_only),
        local_only_published_elsewhere=frozenset(published))


def facts(canonical=None, mirrors=(), **kw):
    base = {"branch": "main", "tracked_dirty": False, "in_progress": False,
            "locked": False, "canonical": canonical, "mirrors": tuple(mirrors)}
    base.update(kw)
    return rc.Facts(**base)


def kinds(actions):
    return [a.kind for a in actions]


# --- is_queue_path / the queue-only boundary ---------------------------------

@pytest.mark.parametrize("path,want", [
    ("docs/directives/A.md", True),
    ("docs/directives/sub/B.md", True),
    ("docs/coverage/x.json", True),
    ("STATUS.md", True),
    ("packages/x.py", False),
    ("docs/ROADMAP.md", False),
    ("docs/directivesX.md", False),      # prefix must include the slash
    ("status.md", False),                # case-sensitive
])
def test_is_queue_path(path, want):
    assert rc.is_queue_path(path) is want


def test_a_merge_commit_is_never_queue_only():
    remote_ = remote(ahead=1, behind=1,
                     remote_only=(commit("r1", *QUEUE),),
                     local_only=(commit("l1", *QUEUE, is_merge=True),))
    assert rc.classify(remote_) is rc.Relation.DIVERGED_REAL


def test_patch_in_other_is_ignorable_whatever_its_paths():
    """A `git cherry` '-' commit is a duplicate patch, not divergence - even
    a real-path one (the rebased-twice 8f79f0ec shape) stays queue-only."""
    remote_ = remote(ahead=1, behind=1,
                     remote_only=(commit("r1", *REAL, patch_in_other=True),),
                     local_only=(commit("l1", *QUEUE),))
    assert rc.classify(remote_) is rc.Relation.DIVERGED_QUEUE_ONLY


def test_divergence_entirely_of_duplicate_patches_is_queue_only():
    remote_ = remote(ahead=1, behind=1,
                     remote_only=(commit("r1", *REAL, patch_in_other=True),),
                     local_only=(commit("l1", *REAL, patch_in_other=True),))
    assert rc.classify(remote_) is rc.Relation.DIVERGED_QUEUE_ONLY


# --- classify(): one row per Relation ----------------------------------------

@pytest.mark.parametrize("remote_,want", [
    (remote(), rc.Relation.EQUAL),
    (remote(behind=2, remote_only=(commit("r1", *REAL),)), rc.Relation.FF),
    (remote(ahead=1, local_only=(commit("l1", *REAL),)),
     rc.Relation.AHEAD_UNPUBLISHED),
    (remote(ahead=1, local_only=(commit("l1", *REAL),), published={"l1"}),
     rc.Relation.AHEAD_PUBLISHED),
    (remote(ahead=1, behind=1,
            remote_only=(commit("r1", *QUEUE),), local_only=(commit("l1", *COVERAGE),)),
     rc.Relation.DIVERGED_QUEUE_ONLY),
    (remote(ahead=1, behind=1,
            remote_only=(commit("r1", *REAL),), local_only=(commit("l1", *QUEUE),)),
     rc.Relation.DIVERGED_REAL),
    (remote(ahead=1, behind=1,
            remote_only=(commit("r1", *QUEUE),), local_only=(commit("l1", *REAL),)),
     rc.Relation.DIVERGED_REAL),          # real on the local side counts too
])
def test_classify(remote_, want):
    assert rc.classify(remote_) is want


def test_ahead_published_needs_a_real_sha_hit_not_just_a_nonempty_set():
    remote_ = remote(ahead=1, local_only=(commit("l1", *REAL),),
                     published={"somebody-else"})
    assert rc.classify(remote_) is rc.Relation.AHEAD_UNPUBLISHED


# --- plan(): the refusal preconditions ----------------------------------------

def test_locked_reports_and_nothing_else():
    assert rc.plan(facts(locked=True)) == [
        rc.Action("report", None, "reconcile lock held")]


def test_wrong_branch_reports():
    actions = rc.plan(facts(branch="directive/x", canonical=remote()))
    assert kinds(actions) == ["report"]
    assert "main" in actions[0].detail


def test_in_progress_reports():
    actions = rc.plan(facts(in_progress=True, canonical=remote()))
    assert kinds(actions) == ["report"]
    assert "in progress" in actions[0].detail


def test_canonical_unreachable_reports_and_never_touches_mirrors():
    mirror = remote(name="forkcopy", ahead=2, local_only=(commit("l1", *QUEUE),))
    actions = rc.plan(facts(canonical=None, mirrors=(mirror,)))
    assert actions == [rc.Action("report", None, "canonical unreachable")]


def test_precondition_order_is_locked_then_branch_then_in_progress():
    assert "lock" in rc.plan(facts(locked=True, branch="x"))[0].detail
    assert "main" in rc.plan(facts(branch="x", in_progress=True,
                                   canonical=None))[0].detail
    assert "in progress" in rc.plan(facts(in_progress=True, canonical=None))[0].detail


# --- plan(): the canonical leg ------------------------------------------------

def test_equal_canonical_is_a_noop_action():
    actions = rc.plan(facts(canonical=remote()))
    assert kinds(actions) == ["none"]


def test_ff_canonical_fast_forwards_local():
    canon = remote(behind=2, remote_only=(commit("r1", *REAL),))
    actions = rc.plan(facts(canonical=canon))
    assert kinds(actions) == ["ff_local"]
    assert actions[0].remote == "origin"


def test_dirty_tree_blocks_the_ff():
    canon = remote(behind=2, remote_only=(commit("r1", *REAL),))
    actions = rc.plan(facts(canonical=canon, tracked_dirty=True))
    assert actions == [rc.Action("report", "origin", "2 behind, dirty")]


def test_ahead_unpublished_queue_only_rebases_then_pushes():
    canon = remote(ahead=2, local_only=(commit("l1", *QUEUE), commit("l2", *STATUS)))
    assert kinds(rc.plan(facts(canonical=canon))) == ["rebase_local", "push_canonical"]


def test_ahead_unpublished_with_a_real_commit_reports_never_rebases():
    canon = remote(ahead=2, local_only=(commit("l1", *QUEUE), commit("l2", *REAL)))
    assert kinds(rc.plan(facts(canonical=canon))) == ["report"]


def test_a_merge_in_the_unpublished_range_reports():
    canon = remote(ahead=1, local_only=(commit("l1", *QUEUE, is_merge=True),))
    assert kinds(rc.plan(facts(canonical=canon))) == ["report"]


def test_ahead_published_pushes_without_rebase():
    canon = remote(ahead=1, local_only=(commit("l1", *REAL),), published={"l1"})
    assert kinds(rc.plan(facts(canonical=canon))) == ["push_canonical"]


def test_diverged_queue_only_merges_then_pushes_canonical():
    canon = remote(ahead=1, behind=1,
                   remote_only=(commit("r1", *QUEUE),),
                   local_only=(commit("l1", *QUEUE),))
    actions = rc.plan(facts(canonical=canon))
    assert kinds(actions) == ["merge_remote", "push_canonical"]
    assert all(a.remote == "origin" for a in actions)


def test_dirty_tree_blocks_the_canonical_merge():
    canon = remote(ahead=1, behind=1,
                   remote_only=(commit("r1", *QUEUE),),
                   local_only=(commit("l1", *QUEUE),))
    assert kinds(rc.plan(facts(canonical=canon, tracked_dirty=True))) == ["report"]


# --- plan(): the mirror legs --------------------------------------------------

def test_mirror_behind_pushes_mirror_never_rebases():
    mirror = remote(name="forkcopy", ahead=2, local_only=(commit("l1", *REAL),))
    actions = rc.plan(facts(canonical=remote(), mirrors=(mirror,)))
    assert kinds(actions) == ["none", "push_mirror"]
    assert actions[1].remote == "forkcopy"


def test_dirty_tree_still_pushes_a_behind_mirror():
    """Spec §5: mirror pushes move refs, not the tree - dirt is irrelevant."""
    mirror = remote(name="forkcopy", ahead=2, local_only=(commit("l1", *REAL),))
    actions = rc.plan(facts(canonical=remote(), mirrors=(mirror,),
                            tracked_dirty=True))
    assert kinds(actions) == ["none", "push_mirror"]


def test_mirror_ahead_queue_only_merges_pushes_canonical_then_mirror():
    mirror = remote(name="forkcopy", behind=1, remote_only=(commit("r1", *QUEUE),))
    actions = rc.plan(facts(canonical=remote(), mirrors=(mirror,)))
    assert kinds(actions) == ["none", "merge_remote", "push_canonical", "push_mirror"]
    assert actions[1].remote == "forkcopy"
    assert actions[2].remote == "origin"      # pushes land on the canonical name
    assert actions[3].remote == "forkcopy"


def test_diverged_queue_only_mirror_takes_the_same_merge_path():
    mirror = remote(name="forkcopy", ahead=1, behind=1,
                    remote_only=(commit("r1", *QUEUE),),
                    local_only=(commit("l1", *QUEUE),))
    actions = rc.plan(facts(canonical=remote(), mirrors=(mirror,)))
    assert kinds(actions) == ["none", "merge_remote", "push_canonical", "push_mirror"]


def test_dirty_tree_blocks_the_mirror_merge():
    mirror = remote(name="forkcopy", behind=1, remote_only=(commit("r1", *QUEUE),))
    actions = rc.plan(facts(canonical=remote(), mirrors=(mirror,),
                            tracked_dirty=True))
    assert kinds(actions) == ["none", "report"]


def test_mirror_with_real_commits_local_lacks_reports():
    mirror = remote(name="forkcopy", behind=1, remote_only=(commit("r1", *REAL),))
    actions = rc.plan(facts(canonical=remote(), mirrors=(mirror,)))
    assert kinds(actions) == ["none", "report"]
    assert actions[1].remote == "forkcopy"


def test_mirror_diverged_real_reports_and_later_mirrors_still_run():
    bad = remote(name="forkcopy", ahead=1, behind=1,
                 remote_only=(commit("r1", *REAL),), local_only=(commit("l1", *QUEUE),))
    fine = remote(name="mirror2", ahead=1, local_only=(commit("l2", *QUEUE),))
    actions = rc.plan(facts(canonical=remote(), mirrors=(bad, fine)))
    assert kinds(actions) == ["none", "report", "push_mirror"]


def test_diverged_real_canonical_stops_all_mirror_actions():
    canon = remote(ahead=1, behind=1,
                   remote_only=(commit("r1", *REAL),), local_only=(commit("l1", *QUEUE),))
    mirror = remote(name="forkcopy", ahead=3, local_only=(commit("l2", *QUEUE),))
    actions = rc.plan(facts(canonical=canon, mirrors=(mirror,)))
    assert kinds(actions) == ["report"]     # the mirror's push_mirror never emits


# --- the contract -------------------------------------------------------------

def _scenario_facts():
    """One Facts per reachable shape, for the action-kind and determinism
    sweeps. Every leg outcome is represented at least once."""
    canon = remote(name="origin")
    return [
        facts(locked=True),
        facts(branch="directive/x"),
        facts(in_progress=True, canonical=canon),
        facts(canonical=None, mirrors=(remote(name="m"),)),
        facts(canonical=canon),
        facts(canonical=remote(behind=1, remote_only=(commit("r1", *REAL),))),
        facts(canonical=remote(behind=1, remote_only=(commit("r1", *REAL),)),
              tracked_dirty=True),
        facts(canonical=remote(ahead=1, local_only=(commit("l1", *QUEUE),))),
        facts(canonical=remote(ahead=1, local_only=(commit("l1", *REAL),))),
        facts(canonical=remote(ahead=1, local_only=(commit("l1", *REAL),),
                               published={"l1"})),
        facts(canonical=remote(ahead=1, behind=1,
                               remote_only=(commit("r1", *QUEUE),),
                               local_only=(commit("l1", *QUEUE),))),
        facts(canonical=remote(ahead=1, behind=1,
                               remote_only=(commit("r1", *REAL),),
                               local_only=(commit("l1", *QUEUE),))),
        facts(canonical=canon, mirrors=(
            remote(name="m1", ahead=1, local_only=(commit("l1", *QUEUE),)),
            remote(name="m2", behind=1, remote_only=(commit("r1", *QUEUE),)),
            remote(name="m3", behind=1, remote_only=(commit("r1", *REAL),)),
        )),
        facts(canonical=canon, mirrors=(remote(name="m", ahead=1,
                                               local_only=(commit("l1", *QUEUE),)),),
              tracked_dirty=True),
    ]


def test_plan_is_deterministic():
    for f in _scenario_facts():
        first, second = rc.plan(f), rc.plan(f)
        assert first == second and first is not second


def test_plan_never_emits_an_action_kind_outside_the_contract():
    allowed = {"ff_local", "rebase_local", "merge_remote", "push_canonical",
               "push_mirror", "report", "none"}
    for f in _scenario_facts():
        assert {a.kind for a in rc.plan(f)} <= allowed
    # and the module's own declaration agrees - no force/reset/delete exists
    assert rc.ACTION_KINDS == frozenset(allowed)


def test_report_actions_always_carry_a_nonempty_detail():
    for f in _scenario_facts():
        for a in rc.plan(f):
            assert a.detail
