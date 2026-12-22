"""The merged-tree re-check and the pass verdict's evidence writer.

Every seam is faked: `git` answers by subcommand, `run` returns the merged
scratch tree's result then the bare-base control's, in order - the same
canned-seams shape test_precheck.py's recheck_seams uses, aimed at the
module's own functions rather than through precheck.review().
"""

import tempfile
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import evidence, precheck_recheck as recheck

BASE_SHA = "b5e1234"


def seams(merged=(0, ""), base=(0, ""), merge=(0, ""), conflicted="",
          worktree_add=(0, ""), refs=("origin/main", "main")):
    """Canned seams for _merged_recheck: `git` resolves the refs it is given,
    takes the worktree/merge plumbing and lists conflicted files when the
    merge fails; `run` answers the merged tree then the base control."""
    calls = {"git": [], "run": []}
    runs = iter([merged, base])

    def git(repo_path, *args):
        calls["git"].append((repo_path, *args))
        if args[0] == "rev-parse":
            return (0, BASE_SHA + "\n") if args[-1] in refs else (1, "")
        if args[:2] == ("worktree", "add"):
            return worktree_add
        if "merge" in args and "--abort" not in args:
            return merge
        if args[0] == "diff" and "--diff-filter=U" in args:
            return (0, conflicted)
        return (0, "")

    def run(command, cwd, timeout):
        calls["run"].append((command, cwd, timeout))
        return next(runs, (0, ""))

    return SimpleNamespace(git=git, run=run, calls=calls)


def scratch_tree(tmp_path, monkeypatch):
    """Land the throwaway worktree under tmp_path - pytest sweeps it either
    way, and the marker/dir assertions do not depend on the system temp."""
    tree = tmp_path / "agentflow-verify-x"

    def mkdtemp(prefix="", dir=None):
        tree.mkdir()
        return str(tree)

    monkeypatch.setattr(tempfile, "mkdtemp", mkdtemp)
    return tree


# --- _tail and _last_count: the output helpers both halves share ----------------


def test_tail_joins_only_the_last_non_empty_lines():
    out = "one\n\ntwo\nthree\nfour\nfive\nsix\n"
    assert recheck._tail(out, lines=3) == "four | five | six"


def test_tail_defaults_to_five_lines_and_strips_each():
    assert recheck._tail(" 1 \n2\n3\n4\n5\n6\n") == "2 | 3 | 4 | 5 | 6"


def test_tail_of_nothing_is_empty():
    assert recheck._tail("") == ""
    assert recheck._tail(None) == ""
    assert recheck._tail("  \n\n") == ""


def test_last_count_is_the_last_match_not_the_first():
    assert recheck._last_count(recheck._PASSED_RE, "1 passed\n9 passed\n") == 9


def test_last_count_is_none_when_the_summary_is_absent():
    assert recheck._last_count(recheck._FAILED_RE, "no counts here") is None
    assert recheck._last_count(recheck._SKIPPED_RE, None) is None


# --- _resolve_sha: origin/<base> before the bare name ---------------------------


def test_resolve_sha_returns_the_first_resolving_ref(tmp_path):
    seen = []

    def git(repo, *args):
        seen.append(args)
        return (0, " sha \n")
    sm = SimpleNamespace(git=git)
    assert recheck._resolve_sha(sm, tmp_path, "origin/main", "main") == "sha"
    assert seen == [("rev-parse", "--verify", "-q", "origin/main")]


def test_resolve_sha_falls_through_to_the_bare_name(tmp_path):
    def git(repo, *args):
        return (0, "abc999\n") if args[-1] == "main" else (128, "")
    sm = SimpleNamespace(git=git)
    assert recheck._resolve_sha(sm, tmp_path, "origin/main", "main") == "abc999"


def test_resolve_sha_is_empty_when_nothing_resolves(tmp_path):
    sm = SimpleNamespace(git=lambda repo, *a: (1, ""))
    assert recheck._resolve_sha(sm, tmp_path, "origin/main", "main") == ""


# --- _merged_recheck: the merged-tree judgment ----------------------------------


def test_an_unresolvable_base_returns_no_recheck(tmp_path):
    sm = seams(refs=())
    assert recheck._merged_recheck(sm, tmp_path, "main", "h", "cmd", 60) is None
    assert not any(c[1] == "worktree" for c in sm.calls["git"])
    assert sm.calls["run"] == []


def test_a_failed_worktree_add_returns_no_recheck(tmp_path, monkeypatch):
    tree = scratch_tree(tmp_path, monkeypatch)
    sm = seams(worktree_add=(1, "boom"))
    assert recheck._merged_recheck(sm, tmp_path, "main", "h", "cmd", 60) is None
    assert sm.calls["run"] == []
    assert not tree.exists()                       # the mkdtemp dir is still swept


def test_the_worktree_is_added_at_the_resolved_base_sha(tmp_path):
    sm = seams(merged=(0, "1 passed\n"))
    recheck._merged_recheck(sm, tmp_path, "main", "h", "the-check", 42)
    add = next(c for c in sm.calls["git"] if c[1:3] == ("worktree", "add"))
    assert add[-1] == BASE_SHA                     # origin/main's sha, not the name
    command, cwd, timeout = sm.calls["run"][0]
    assert command == "the-check" and timeout == 42
    assert cwd == Path(add[-2])                    # the run happens in the scratch tree


def test_the_merge_pulls_the_reviewed_head(tmp_path):
    sm = seams(merged=(0, "1 passed\n"))
    recheck._merged_recheck(sm, tmp_path, "main", "head-sha", "cmd", 60)
    merge = next(c for c in sm.calls["git"] if "merge" in c and "--abort" not in c)
    assert merge[-1] == "head-sha"


def test_a_clean_merged_run_is_clear_without_a_control(tmp_path):
    sm = seams(merged=(0, "39 passed\n"))
    kind, reason, out = recheck._merged_recheck(sm, tmp_path, "main", "h", "cmd", 60)
    assert (kind, reason, out) == ("clear", "", "39 passed\n")
    assert len(sm.calls["run"]) == 1               # a clear merge needs no control


def test_a_timed_out_merged_run_is_unknown_not_a_block(tmp_path):
    sm = seams(merged=("timeout", "timed out"))
    kind, reason, _ = recheck._merged_recheck(sm, tmp_path, "main", "h", "cmd", 60)
    assert kind == "unknown"
    assert "timed out" in reason and "not a failure" in reason
    assert len(sm.calls["run"]) == 1               # a timeout runs no control


def test_a_merge_conflict_blocks_naming_the_files(tmp_path):
    sm = seams(merge=(1, "CONFLICT"), conflicted="src/a.py\nsrc/b.py\n")
    kind, reason, _ = recheck._merged_recheck(sm, tmp_path, "main", "h", "cmd", 60)
    assert (kind, reason) == ("block", "merge conflicts: src/a.py, src/b.py")
    assert sm.calls["run"] == []
    assert any(c[1:] == ("merge", "--abort") for c in sm.calls["git"])


def test_a_merge_error_without_a_conflict_list_returns_no_recheck(tmp_path):
    sm = seams(merge=(128, "fatal: not a merge"))
    assert recheck._merged_recheck(sm, tmp_path, "main", "h", "cmd", 60) is None
    assert any(c[1:] == ("merge", "--abort") for c in sm.calls["git"])


def test_a_base_side_only_conflict_is_taken_from_the_base(tmp_path):
    """A STATUS.md-only conflict resolves to the base side (the merge
    convention verify._BASE_SIDE_FILES carries) and the check still runs."""
    sm = seams(merged=(0, "5 passed\n"), merge=(1, "CONFLICT"), conflicted="STATUS.md\n")
    kind, _, out = recheck._merged_recheck(sm, tmp_path, "main", "h", "cmd", 60)
    assert kind == "clear" and out == "5 passed\n"
    assert any(c[1:3] == ("checkout", "--ours") for c in sm.calls["git"])
    assert any("commit" in c[1:] for c in sm.calls["git"])


def test_a_failure_the_base_does_not_share_blocks(tmp_path):
    red = "FAILED t/test_x.py::test_x\n1 failed\n"
    sm = seams(merged=(1, red), base=(0, "39 passed\n"))
    kind, reason, out = recheck._merged_recheck(sm, tmp_path, "main", "h", "cmd", 60)
    assert kind == "block"
    assert reason == ("check failed (1) merged onto main; "
                      "new vs main: t/test_x.py::test_x")
    assert out == red                                # the merged output rides along


def test_several_new_failures_name_the_first_and_count_the_rest(tmp_path):
    red = "FAILED t/b.py::t2\nFAILED t/a.py::t1\nFAILED t/c.py::t3\n3 failed\n"
    sm = seams(merged=(1, red), base=(0, "9 passed\n"))
    kind, reason, _ = recheck._merged_recheck(sm, tmp_path, "main", "h", "cmd", 60)
    assert kind == "block"
    assert reason == ("check failed (1) merged onto main; "
                      "new vs main: t/a.py::t1 (+2 more)")


def test_failures_the_base_shares_are_not_the_branchs(tmp_path):
    red = "FAILED t/x.py::t\n1 failed\n"
    sm = seams(merged=(1, red), base=(1, red))
    kind, reason, _ = recheck._merged_recheck(sm, tmp_path, "main", "h", "cmd", 60)
    assert kind == "unknown"
    assert reason == ("check still fails merged onto main, but every defect "
                      "is also red on main - not this branch's")


def test_skips_the_merge_adds_block_against_the_zero_floor(tmp_path):
    sm = seams(merged=(0, "10 passed, 2 skipped\n"), base=(0, "10 passed\n"))
    kind, reason, _ = recheck._merged_recheck(sm, tmp_path, "main", "h", "cmd", 60)
    assert (kind, reason) == ("block",
                             "check shows 2 skipped merged onto main "
                             "- the floor is 0 skipped")


def test_skips_the_base_already_had_do_not_block(tmp_path):
    out = "10 passed, 2 skipped\n"
    sm = seams(merged=(0, out), base=(0, out))
    kind, _, _ = recheck._merged_recheck(sm, tmp_path, "main", "h", "cmd", 60)
    assert kind == "unknown"


def test_an_unparseable_red_blocks_when_the_base_is_clean(tmp_path):
    """A nonzero exit with no FAILED/ERROR lines and a clean control: a defect
    the merge introduced that cannot be named - still the branch's."""
    sm = seams(merged=(1, "first\nboom\n"), base=(0, "9 passed\n"))
    kind, reason, _ = recheck._merged_recheck(sm, tmp_path, "main", "h", "cmd", 60)
    assert kind == "block"
    assert reason == "check failed (1) merged onto main: first | boom"


def test_an_unparseable_red_the_base_shares_is_unknown(tmp_path):
    sm = seams(merged=(1, "boom\n"), base=(1, "boom\n"))
    kind, reason, _ = recheck._merged_recheck(sm, tmp_path, "main", "h", "cmd", 60)
    assert kind == "unknown"
    assert reason == ("check fails merged onto main and on main itself; "
                      "not proven this branch's")


def test_a_timed_out_base_control_cannot_exonerate_the_red(tmp_path):
    """bcode == 'timeout' leaves empty base failures/skips: a merged red the
    control could not answer for is still the branch's."""
    sm = seams(merged=(1, "boom\n"), base=("timeout", ""))
    kind, reason, _ = recheck._merged_recheck(sm, tmp_path, "main", "h", "cmd", 60)
    assert kind == "block"
    assert reason.startswith("check failed (1) merged onto main:")


def test_the_base_control_reuses_the_same_tree_at_the_base_sha(tmp_path):
    sm = seams(merged=(1, "FAILED t/x.py::t\n1 failed\n"), base=(0, "ok\n"))
    recheck._merged_recheck(sm, tmp_path, "main", "h", "cmd", 60)
    merged_run, base_run = sm.calls["run"]
    assert merged_run[1] == base_run[1]
    assert any(c[1:] == ("checkout", "-q", "--detach", BASE_SHA)
               for c in sm.calls["git"])


def test_prepare_and_cleanup_wrap_the_check_runs(tmp_path):
    order = []
    sm = seams(merged=(1, "FAILED t/x.py::t\n1 failed\n"), base=(0, "ok\n"))
    sm.prepare = lambda repo, tree: order.append("prepare")
    sm.cleanup = lambda tree: order.append("cleanup")
    recheck._merged_recheck(sm, tmp_path, "main", "h", "cmd", 60)
    assert order == ["prepare", "cleanup"]
    assert any(c[1:3] == ("worktree", "remove") for c in sm.calls["git"])
    assert any(c[1:] == ("worktree", "prune") for c in sm.calls["git"])


def test_the_marker_and_tree_are_swept_on_every_path(tmp_path, monkeypatch):
    """The .janitor.json marker is the janitor's proof-of-dead while the check
    runs; the finally removes it, the worktree and the mkdtemp dir itself."""
    tree = scratch_tree(tmp_path, monkeypatch)
    marker = tmp_path / "agentflow-verify-x.janitor.json"
    sm = seams()
    live = []

    def run(command, cwd, timeout):
        live.append(marker.exists())
        return (0, "1 passed\n")
    sm.run = run
    recheck._merged_recheck(sm, tmp_path, "main", "h", "cmd", 60)
    assert live == [True]
    assert not marker.exists() and not tree.exists()


# --- _write_evidence: the pass verdict's Evidence record ------------------------


def wsettings(tmp_path):
    return SimpleNamespace(state_dir=tmp_path / "state")


def evidence_git(calls=None, base_sha=BASE_SHA, tree_oid="tree9f8"):
    def git(repo_path, *args):
        if calls is not None:
            calls.append(args)
        if args[0] == "rev-parse":
            return (0, base_sha + "\n") if base_sha else (1, "")
        if args[0] == "merge-tree":
            return (0, tree_oid + "\n")
        return (0, "")
    return git


def test_no_state_dir_writes_no_record(tmp_path):
    sm = SimpleNamespace(git=evidence_git())
    out = recheck._write_evidence({"repo": "R"}, tmp_path, "main", "abc123",
                                  lambda: {"a.py"}, "1 passed\n", "cmd",
                                  SimpleNamespace(), sm)
    assert out == ""


def test_the_record_carries_the_diff_scope_and_the_check_counts(tmp_path):
    st = wsettings(tmp_path)
    sm = SimpleNamespace(git=evidence_git())
    out = recheck._write_evidence({"repo": "R", "branch": "directive/d"},
                                  tmp_path, "main", "abc123",
                                  lambda: {"src/b.py", "docs/a.md"},
                                  "4 passed, 1 failed, 2 skipped\n",
                                  "uv run pytest -q", st, sm)
    rec = evidence.read("R", "abc123", st.state_dir)
    assert out == str(evidence.path_for(st.state_dir, "R", "abc123"))
    assert rec.scope == ["docs/a.md", "src/b.py"]    # the diff's files, sorted
    assert rec.suite == {"passed": 4, "failed": 1, "skipped": 2,
                       "cmd": "uv run pytest -q"}
    assert rec.head == "abc123" and rec.base == BASE_SHA
    assert rec.merged_tree == "tree9f8" and rec.lint is None
    assert rec.branch == "directive/d"


def test_the_repo_falls_back_to_the_checkout_name(tmp_path):
    st = wsettings(tmp_path)
    sm = SimpleNamespace(git=evidence_git())
    recheck._write_evidence({}, tmp_path, "main", "h", lambda: set(),
                            "1 passed\n", "cmd", st, sm)
    rec = evidence.read(tmp_path.name, "h", st.state_dir)
    assert rec.repo == tmp_path.name and rec.scope == []


def test_an_unresolvable_base_records_the_name_not_a_sha(tmp_path):
    st = wsettings(tmp_path)
    calls = []
    sm = SimpleNamespace(git=evidence_git(calls, base_sha=""))
    recheck._write_evidence({"repo": "R"}, tmp_path, "main", "h",
                            lambda: set(), "1 passed\n", "cmd", st, sm)
    rec = evidence.read("R", "h", st.state_dir)
    assert rec.base == "main"
    assert calls[1] == ("merge-tree", "--write-tree", "main", "h")


def test_a_broken_diff_callback_returns_empty_not_an_error(tmp_path):
    """Bookkeeping never changes a verdict: a memoised-diff failure is ""
    back to the caller, not an exception."""
    st = wsettings(tmp_path)
    sm = SimpleNamespace(git=evidence_git())

    def broken():
        raise RuntimeError("memoised diff exploded")
    assert recheck._write_evidence({"repo": "R"}, tmp_path, "main", "h",
                                   broken, "1 passed\n", "cmd", st, sm) == ""


# --- the machine-wide heavy-test slot ------------------------------------------


def test_each_check_run_is_held_by_the_heavy_test_slot(tmp_path, monkeypatch):
    """Both suite invocations - the merged run and the bare-base control - take
    the one-suite-per-machine slot; the clone/merge plumbing around them does
    not (heavy_test_slot)."""
    import contextlib

    held, verbs = [], []

    @contextlib.contextmanager
    def fake_slot(verb="", **kwargs):
        verbs.append(verb)
        held.append(True)
        try:
            yield
        finally:
            held.pop()

    monkeypatch.setattr(recheck.heavy_test_slot, "slot", fake_slot)
    sm = seams(merged=(1, "1 failed\nFAILED t.py::a\n"), base=(0, "1 passed\n"))
    inside = []
    plain_run = sm.run

    def run(command, cwd, timeout):
        inside.append(bool(held))
        return plain_run(command, cwd, timeout)

    sm.run = run
    recheck._merged_recheck(sm, tmp_path, "main", "head-sha", "cmd", 60)
    assert inside == [True, True]                  # both runs held a slot
    assert not held                                # and released it after each
    assert len(verbs) == 2 and all("head-sha" in v or "main" in v for v in verbs)
