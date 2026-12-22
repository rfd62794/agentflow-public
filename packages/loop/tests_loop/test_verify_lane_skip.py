"""verify_lane_skip - the lane's two no-suite skips (Verify_Lane_Skip_Merged_And_Backoff).

- already_merged: a recorded head sha already an ancestor of the merge target
  is skipped before any classification or suite run - a verdict on a fixed
  sha cannot change.
- the backoff ledger: a timed-out run writes durable state under state_dir,
  and the same (repo, branch, sha) is not re-picked for 24h; a moved head is
  a different key and runs immediately.

Real git against a local bare origin (test_verify_lane's clone fixtures,
imported); scan and verify are faked - no real suite runs here either.
"""

import time
from types import SimpleNamespace

from agentflow_loop import verify, verify_lane, verify_lane_skip
from tests_loop.test_verify_lane import (  # noqa: F401 - the lane-lock fixture
    _release_held_lane_locks, branch, clone, directive, git, scan_of)


def _candidate(sha, branch_name="feat", base="main"):
    return verify_lane.Candidate(repo="work", file="D.md",
                                 path=None, branch=branch_name,
                                 base_branch=base, sha=sha,
                                 sha_source="head_commit")


# ---- already_merged ------------------------------------------------------------


def test_a_merge_committed_head_is_already_merged(clone):
    """The --no-ff shape: the branch tip sits under the merge commit's second
    parent - ancestry still proves the landing."""
    branch(clone, "feat", {"lib.py": "y = 2\n"})
    sha = git(clone, "rev-parse", "origin/feat").strip()
    git(clone, "checkout", "-q", "main")
    git(clone, "merge", "-q", "--no-ff", "-m", "merge feat", "feat")
    git(clone, "push", "-q", "origin", "main")
    seams = SimpleNamespace(git=verify._git)
    assert verify_lane_skip.already_merged(seams, clone,
                                           _candidate(sha), "origin") is True


def test_a_fast_forwarded_head_is_already_merged(clone):
    """The ff shape: after the push the branch tip IS on main's chain."""
    branch(clone, "feat", {"lib.py": "y = 2\n"})
    sha = git(clone, "rev-parse", "origin/feat").strip()
    git(clone, "checkout", "-q", "main")
    git(clone, "merge", "-q", "--ff-only", "feat")
    git(clone, "push", "-q", "origin", "main")
    seams = SimpleNamespace(git=verify._git)
    assert verify_lane_skip.already_merged(seams, clone,
                                           _candidate(sha), "origin") is True


def test_an_unmerged_head_is_not_skipped(clone):
    branch(clone, "feat", {"lib.py": "y = 2\n"})
    sha = git(clone, "rev-parse", "origin/feat").strip()
    seams = SimpleNamespace(git=verify._git)
    assert verify_lane_skip.already_merged(seams, clone,
                                           _candidate(sha), "origin") is False


def test_a_failing_git_seam_never_skips(clone):
    """merge-base refusing for any reason (missing sha, dead remote, a bad
    base) answers False - never a skip on doubt."""
    seams = SimpleNamespace(git=lambda *a: (128, "boom"))
    assert verify_lane_skip.already_merged(seams, clone,
                                           _candidate("a" * 40),
                                           "origin") is False


def test_pr_state_merged_skips_even_without_ancestry(clone):
    """The optional pr_state seam: a MERGED answer is the same evidence when
    git cannot prove ancestry; any other answer falls through to it."""
    branch(clone, "feat", {"lib.py": "y = 2\n"})
    sha = git(clone, "rev-parse", "origin/feat").strip()   # pushed, not merged
    seams = SimpleNamespace(git=verify._git,
                            pr_state=lambda root, b: "MERGED")
    assert verify_lane_skip.already_merged(seams, clone,
                                           _candidate(sha), "origin") is True
    seams = SimpleNamespace(git=verify._git,
                            pr_state=lambda root, b: "OPEN")
    assert verify_lane_skip.already_merged(seams, clone,
                                           _candidate(sha), "origin") is False


def test_run_one_skips_a_merged_candidate_and_verifies_the_next(clone, tmp_path):
    """The Tower defect, closed: a Review row whose recorded head is already
    on origin/main is skipped before the suite - and the pass still runs the
    next candidate."""
    branch(clone, "feat", {"lib.py": "y = 2\n"})
    head = git(clone, "rev-parse", "origin/feat").strip()
    git(clone, "checkout", "-q", "main")
    git(clone, "merge", "-q", "--no-ff", "-m", "merge feat", "feat")
    git(clone, "push", "-q", "origin", "main")
    directive(clone, "Merged.md", branch_name="feat", head=head)
    branch(clone, "feat2", {"other.py": "z = 3\n"})
    directive(clone, "Next.md", branch_name="feat2")
    rep = verify.Report(branch="feat2", safe=True,
                        line="safe-merge: verified x")
    calls, log = [], []
    seams = SimpleNamespace(
        scan=scan_of(("work", clone / "docs" / "directives" / "Merged.md"),
                     ("work", clone / "docs" / "directives" / "Next.md")),
        git=verify._git, free_ram=lambda: 20.0, log=log.append,
        verify=lambda repo_root, b, base, expected_sha=None:
        calls.append(b) or rep)
    payload = verify_lane.run_one(tmp_path, tmp_path / "sd", "t", seams=seams)
    assert calls == ["feat2"]                 # the merged head never ran a suite
    assert payload is not None and payload["branch"] == "feat2"
    assert any("already merged" in line for line in log)


def test_a_wholly_merged_pass_returns_none(clone, tmp_path):
    """Every candidate already merged: the pass closes nothing, runs nothing."""
    branch(clone, "feat", {"lib.py": "y = 2\n"})
    head = git(clone, "rev-parse", "origin/feat").strip()
    git(clone, "checkout", "-q", "main")
    git(clone, "merge", "-q", "--no-ff", "-m", "merge feat", "feat")
    git(clone, "push", "-q", "origin", "main")
    directive(clone, "Merged.md", branch_name="feat", head=head)
    seams = SimpleNamespace(
        scan=scan_of(("work", clone / "docs" / "directives" / "Merged.md")),
        git=verify._git, free_ram=lambda: 20.0,
        verify=lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("verify must not run on an already-merged head")))
    assert verify_lane.run_one(tmp_path, tmp_path / "sd", "t",
                               seams=seams) is None


# ---- the timeout backoff ledger -------------------------------------------------


def test_timed_out_reads_the_runner_marker_from_the_tail():
    rep = verify.Report(branch="x",
                        tail=["(killed after the request timeout)",
                              "<timed out>"])
    assert verify_lane_skip.timed_out(rep) is True
    assert verify_lane_skip.timed_out(verify.Report(branch="x")) is False
    assert verify_lane_skip.timed_out(
        verify.Report(branch="x", tail=["the <timed out> word mid-line"])) \
        is False


def test_the_backoff_window_and_keying(tmp_path):
    sd = tmp_path / "sd"
    now = time.time()
    verify_lane_skip.record_timeout(sd, "work", "feat", "abc", now)
    assert verify_lane_skip.backed_off(sd, "work", "feat", "abc", now + 1)
    assert verify_lane_skip.backoff_left(
        sd, "work", "feat", "abc", now + 1) > 0
    # a day later the sha runs again
    assert not verify_lane_skip.backed_off(
        sd, "work", "feat", "abc", now + verify_lane_skip.BACKOFF_S + 1)
    # a moved head is a different key - never backed off
    assert not verify_lane_skip.backed_off(
        sd, "work", "feat", "def", now + 1)
    assert not verify_lane_skip.backed_off(
        sd, "work", "other", "abc", now + 1)
    # a completed (non-timeout) run clears the key
    verify_lane_skip.clear_timeout(sd, "work", "feat", "abc")
    assert not verify_lane_skip.backed_off(sd, "work", "feat", "abc", now + 1)


def test_a_corrupt_or_missing_ledger_reads_as_empty(tmp_path):
    sd = tmp_path / "sd"
    assert not verify_lane_skip.backed_off(sd, "w", "b", "s", time.time())
    sd.mkdir()
    (sd / verify_lane_skip.BACKOFF_FILE).write_text("{ not json",
                                                   encoding="utf-8")
    assert not verify_lane_skip.backed_off(sd, "w", "b", "s", time.time())
    verify_lane_skip.record_timeout(sd, "w", "b", "s", time.time())
    assert verify_lane_skip.backed_off(sd, "w", "b", "s", time.time())


def test_a_timed_out_run_records_the_backoff_and_the_sha_is_skipped(
        clone, tmp_path):
    """A verify killed mid-suite (head_mismatch keeps it from writing a stored
    report, the shape that re-picked every pass) still leaves durable state:
    the ledger. The next pass never calls verify for that sha."""
    branch(clone, "feat", {"lib.py": "y = 2\n"})
    directive(clone, "D.md", branch_name="feat")
    sha = git(clone, "rev-parse", "origin/feat").strip()
    sd = tmp_path / "sd"
    rep = verify.Report(branch="feat", head=sha, reasons=["suite timed out"],
                        tail=["(killed)", "<timed out>"], head_mismatch=True)
    calls = []
    seams = SimpleNamespace(
        scan=scan_of(("work", clone / "docs" / "directives" / "D.md")),
        git=verify._git, free_ram=lambda: 20.0,
        verify=lambda repo_root, b, base, expected_sha=None:
        calls.append(b) or rep)
    assert verify_lane.run_one(tmp_path, sd, "t", seams=seams) is None
    assert calls == ["feat"]
    assert verify_lane_skip.backed_off(sd, "work", "feat", sha, time.time())
    # the same pass again: the sha is parked before any verify call
    calls.clear()
    assert verify_lane.run_one(tmp_path, sd, "t", seams=seams) is None
    assert calls == []


def test_a_non_timeout_run_clears_the_backoff(clone, tmp_path):
    branch(clone, "feat", {"lib.py": "y = 2\n"})
    directive(clone, "D.md", branch_name="feat")
    sha = git(clone, "rev-parse", "origin/feat").strip()
    sd = tmp_path / "sd"
    verify_lane_skip.record_timeout(sd, "work", "feat", sha, time.time())
    rep = verify.Report(branch="feat", safe=True, line="safe-merge: ok")
    seams = SimpleNamespace(
        scan=scan_of(("work", clone / "docs" / "directives" / "D.md")),
        git=verify._git, free_ram=lambda: 20.0,
        verify=lambda repo_root, b, base, expected_sha=None: rep)
    # pre-seeded backoff means this sha stays parked this pass...
    assert verify_lane.run_one(tmp_path, sd, "t", seams=seams) is None
    # ...and once the record is gone the pass runs and clears nothing it
    # wrote: the completed report is the durable state again.
    verify_lane_skip.clear_timeout(sd, "work", "feat", sha)
    assert verify_lane.run_one(tmp_path, sd, "t", seams=seams) is not None
    assert not verify_lane_skip.backed_off(sd, "work", "feat", sha,
                                           time.time())


def test_a_git_seam_that_answers_zero_without_reading_the_repo_never_skips(clone):
    """Exit 0 from merge-base is only proof when the target resolved to a real
    commit first; a blanket (0, "") answer is doubt, not a skip."""
    seams = SimpleNamespace(git=lambda *a, **k: (0, ""))
    assert verify_lane_skip.already_merged(seams, clone,
                                           _candidate("a" * 40),
                                           "origin") is False


# ---- the stale-head park (Verify_Lane_Stale_Ref_Backoff) -------------------------
#
# A stale_ref abort saved no report and nothing remembered it, so the same row
# won the one-run-per-pass slot forever (PhantomArbiter Boot_Without_Ghost_Imports:
# row at c6bcdbd, origin at 9778ce4). The recorded sha now parks in the same
# ledger under kind "stale_head" for the same 24h window.


def test_the_stale_head_backoff_window_and_keying(tmp_path):
    sd = tmp_path / "sd"
    now = time.time()
    verify_lane_skip.record_stale_head(sd, "work", "feat", "abc", "def", now)
    assert verify_lane_skip.stale_backed_off(sd, "work", "feat", "abc", now + 1)
    assert verify_lane_skip.stale_backoff_left(
        sd, "work", "feat", "abc", now + 1) > 0
    # a day later the recorded sha is tried again
    assert not verify_lane_skip.stale_backed_off(
        sd, "work", "feat", "abc", now + verify_lane_skip.BACKOFF_S + 1)
    # a row that recorded a new head is a different key - never backed off
    assert not verify_lane_skip.stale_backed_off(
        sd, "work", "feat", "new-sha", now + 1)
    assert not verify_lane_skip.stale_backed_off(
        sd, "work", "other", "abc", now + 1)
    entry = verify_lane_skip.stale_head(sd, "work", "feat", "abc")
    assert entry["kind"] == "stale_head" and entry["resolved_sha"] == "def"


def test_timeout_and_stale_entries_do_not_clear_each_other(tmp_path):
    """The two signals share the ledger file and the (repo, branch, sha) key
    shape: a timeout parked on one sha and a stale head on another stand
    side by side, and a stale_head record that lands on a timeout's own key
    carries the park along instead of clearing it."""
    sd = tmp_path / "sd"
    now = time.time()
    verify_lane_skip.record_timeout(sd, "work", "feat", "sha-a", now)
    verify_lane_skip.record_stale_head(sd, "work", "feat", "sha-b", None, now)
    assert verify_lane_skip.backed_off(sd, "work", "feat", "sha-a", now + 1)
    assert verify_lane_skip.stale_backed_off(sd, "work", "feat", "sha-b", now + 1)
    # a stale entry never reads as a timeout, nor the reverse
    assert not verify_lane_skip.backed_off(sd, "work", "feat", "sha-b", now + 1)
    assert not verify_lane_skip.stale_backed_off(
        sd, "work", "feat", "sha-a", now + 1)
    # clearing the timeout leaves the stale park standing
    verify_lane_skip.clear_timeout(sd, "work", "feat", "sha-a")
    assert not verify_lane_skip.backed_off(sd, "work", "feat", "sha-a", now + 1)
    assert verify_lane_skip.stale_backed_off(sd, "work", "feat", "sha-b", now + 1)
    # the same key can carry both: a timeout a stale_ref run displaced stays
    # parked under the stale record, and clearing it keeps the stale park
    verify_lane_skip.record_timeout(sd, "work", "feat", "sha-b", now)
    verify_lane_skip.record_stale_head(sd, "work", "feat", "sha-b", None, now)
    assert verify_lane_skip.backed_off(sd, "work", "feat", "sha-b", now + 1)
    assert verify_lane_skip.stale_backed_off(sd, "work", "feat", "sha-b", now + 1)
    verify_lane_skip.clear_timeout(sd, "work", "feat", "sha-b")
    assert not verify_lane_skip.backed_off(sd, "work", "feat", "sha-b", now + 1)
    assert verify_lane_skip.stale_backed_off(sd, "work", "feat", "sha-b", now + 1)


def test_a_corrupt_ledger_reads_as_empty_for_stale_heads(tmp_path):
    sd = tmp_path / "sd"
    sd.mkdir()
    (sd / verify_lane_skip.BACKOFF_FILE).write_text("{ not json",
                                                   encoding="utf-8")
    assert not verify_lane_skip.stale_backed_off(sd, "w", "b", "s", time.time())
    assert verify_lane_skip.stale_head(sd, "w", "b", "s") is None
    verify_lane_skip.record_stale_head(sd, "w", "b", "s", None, time.time())
    assert verify_lane_skip.stale_backed_off(sd, "w", "b", "s", time.time())


def test_a_stale_ref_pass_parks_the_sha_and_the_next_pass_verifies_the_next(
        clone, tmp_path):
    """The Tower defect, closed: the stale_ref abort records the row's recorded
    sha, saves no report, and the NEXT pass skips that candidate before any
    verify call - the run slot goes to the next candidate."""
    branch(clone, "feat", {"lib.py": "y = 2\n"})
    stale_sha = "c" * 40                     # the row's recorded head, now stale
    directive(clone, "Stale.md", branch_name="feat", head=stale_sha)
    branch(clone, "feat2", {"other.py": "z = 3\n"})
    directive(clone, "Next.md", branch_name="feat2")
    sd = tmp_path / "sd"
    stale_rep = verify.Report(
        branch="feat", head_mismatch=True,
        reasons=[f"branch feat on origin is {'f' * 7}, "
                 f"PR/row head is {stale_sha[:7]}"])
    good_rep = verify.Report(branch="feat2", safe=True,
                             line="safe-merge: verified x")
    calls, logged = [], []
    seams = SimpleNamespace(
        scan=scan_of(("work", clone / "docs" / "directives" / "Stale.md"),
                     ("work", clone / "docs" / "directives" / "Next.md")),
        git=verify._git, free_ram=lambda: 20.0, log=logged.append,
        verify=lambda repo_root, b, base, expected_sha=None:
        calls.append(b) or (stale_rep if b == "feat" else good_rep))
    assert verify_lane.run_one(tmp_path, sd, "t", seams=seams) is None
    assert calls == ["feat"]
    assert verify_lane.stored_report(sd, "work", "feat", stale_sha) is None
    assert verify_lane_skip.stale_backed_off(sd, "work", "feat", stale_sha,
                                             time.time())
    # pass 2: the parked sha is skipped before the suite; feat2 gets the slot
    calls.clear()
    payload = verify_lane.run_one(tmp_path, sd, "t", seams=seams)
    assert calls == ["feat2"]
    assert payload is not None and payload["branch"] == "feat2"
    assert any(f"skip work/feat @ {stale_sha[:7]}: stale head "
               "(resolved unknown), backoff " in line for line in logged)
    assert ("pass: 2 candidate(s) seen, 0 already reported, verified 1; "
            "skipped 1 (merged 0, timeout-backoff 0, stale-head 1); the rest "
            "wait for the next pass (one run per pass by design)") in logged


def test_the_nothing_to_verify_line_carries_the_skip_counts(clone, tmp_path):
    """Follow-up B from the #848 review: a pass that skipped everything reads
    differently from an empty queue."""
    branch(clone, "feat", {"lib.py": "y = 2\n"})
    sha = git(clone, "rev-parse", "origin/feat").strip()
    directive(clone, "D.md", branch_name="feat", head=sha)
    sd = tmp_path / "sd"
    verify_lane_skip.record_stale_head(sd, "work", "feat", sha, None,
                                       time.time())
    logged = []
    seams = SimpleNamespace(
        scan=scan_of(("work", clone / "docs" / "directives" / "D.md")),
        git=verify._git, free_ram=lambda: 20.0, log=logged.append,
        verify=lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("a parked stale head must not run")))
    assert verify_lane.run_one(tmp_path, sd, "t", seams=seams) is None
    assert ("pass: nothing to verify; skipped 1 (merged 0, timeout-backoff 0, "
            "stale-head 1)") in logged
