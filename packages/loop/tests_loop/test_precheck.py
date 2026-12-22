"""The review pre-check answers mechanically what used to cost a Claude run.

Every seam is faked: no real subprocess runs here, and the "repos" are just
tmp_path folders so `workdir.is_dir()` has something to answer.
"""

import json
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import precheck


def trigger(tmp_path, workdir=None, **over):
    t = {"kind": "review", "repo": "R", "file": "D.md", "branch": "directive/d",
         "base_branch": "main", "sha": "abc123", "key": "review:R/D.md@abc123",
         "workdir": str(tmp_path if workdir is None else workdir)}
    t.update(over)
    return t


def settings(tmp_path, review=None):
    return SimpleNamespace(workspace=tmp_path, review=review or {})


def seams(rev_list=(0, "1\n"), diff=(0, ""), run=(0, ""), log_tail="", symbolic_ref=(1, "")):
    """Canned seams: `git` answers by subcommand, `run` returns one result."""
    calls = {"git": [], "run": []}

    def git(repo_path, *args):
        calls["git"].append((repo_path, *args))
        if args[0] == "rev-list":
            return rev_list
        if args[0] == "symbolic-ref":
            return symbolic_ref
        return diff

    def run_command(command, cwd, timeout):
        calls["run"].append((command, cwd, timeout))
        return run

    return SimpleNamespace(git=git, run=run_command,
                           log_tail=lambda repo, file: log_tail, calls=calls)


def workdir(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    return wt


def mass_seams(deleted: int, base_files: int, diff=(0, ""), diff_fail=False):
    """Canned seams where the mass-deletion counts are real: `--diff-filter=D`
    lists `deleted` names, `ls-tree` lists `base_files`; integrity sees `diff`."""
    def git(repo_path, *args):
        if args[0] == "rev-list":
            return (0, "1\n")
        if args[0] == "symbolic-ref":
            return (1, "")
        if args[0] == "diff" and "--diff-filter=D" in args:
            if diff_fail:
                return (128, "fatal: bad revision\n")
            return (0, "".join(f"gone{i}.py\n" for i in range(deleted)))
        if args[0] == "ls-tree":
            return (0, "".join(f"base{i}.py\n" for i in range(base_files)))
        return diff

    return SimpleNamespace(git=git, run=lambda *a: (0, ""), log_tail=lambda *a: "")


def test_no_commits_beyond_base_blocks(tmp_path):
    v = precheck.review(trigger(tmp_path), "# D\n", settings(tmp_path),
                        seams(rev_list=(0, "0\n")))
    assert v.kind == "block" and v.reason == "no commits beyond main"


def test_base_branch_comes_from_the_trigger(tmp_path):
    sm = seams(rev_list=(0, "0\n"))
    v = precheck.review(trigger(tmp_path, base_branch="develop"), "# D\n",
                        settings(tmp_path), sm)
    assert v.reason == "no commits beyond develop"
    assert sm.calls["git"][0][-1] == "develop..abc123"


def test_commits_are_counted_at_the_triggers_head_sha_not_a_local_ref(tmp_path):
    """2026-09-26: a stale LOCAL directive/* ref (left by an old worktree) sat at the
    base commit while rfd62794 held 7 work commits; counting base..<branch name>
    blocked good work. The trigger's sha is the exact head under review."""
    sm = seams(rev_list=(0, "7\n"))
    v = precheck.review(trigger(tmp_path, workdir=workdir(tmp_path), sha="31938cfe"),
                        "# D\n", settings(tmp_path), sm)
    assert v.reason != "no commits beyond main"
    assert sm.calls["git"][0][-1] == "main..31938cfe"


def test_every_git_step_reads_the_triggers_head_sha(tmp_path):
    """2026-09-26 00:08: Done_Gate_Stacked_Base blocked 'could not inspect the diff
    (git exit 128)' - the commit count used the sha but the diff/deletion/integrity
    steps still named the branch, which this checkout had no local ref for (the
    Tower pushed it)."""
    sm = seams(rev_list=(0, "3\n"))
    precheck.review(trigger(tmp_path, workdir=workdir(tmp_path), sha="f520e67e"),
                    "# D\n", settings(tmp_path), sm)
    named = [c for c in sm.calls["git"] if any("directive/d" in str(a) for a in c[1:])]
    assert named == []
    assert any("main...f520e67e" in str(a) for c in sm.calls["git"] for a in c[1:])


def test_without_a_sha_the_branch_name_is_still_counted(tmp_path):
    sm = seams(rev_list=(0, "0\n"))
    v = precheck.review(trigger(tmp_path, sha=None), "# D\n", settings(tmp_path), sm)
    assert v.reason == "no commits beyond main"
    assert sm.calls["git"][0][-1] == "main..directive/d"


def test_missing_base_branch_resolves_the_repos_real_default(tmp_path):
    """A repo whose default branch is `master` (PhantomArbiter) must not be diffed
    against a hardcoded `main` - that made a real review (Smart_Resource_Management,
    2026-09-22) block on 'could not inspect the diff (git exit 128)' over good work."""
    sm = seams(rev_list=(0, "0\n"), symbolic_ref=(0, "refs/remotes/origin/master\n"))
    v = precheck.review(trigger(tmp_path, base_branch=None), "# D\n", settings(tmp_path), sm)
    assert v.reason == "no commits beyond master"
    assert sm.calls["git"][1][-1] == "master..abc123"


def test_missing_base_branch_falls_back_to_main_if_symbolic_ref_fails(tmp_path):
    sm = seams(rev_list=(0, "0\n"), symbolic_ref=(1, ""))
    v = precheck.review(trigger(tmp_path, base_branch=None), "# D\n", settings(tmp_path), sm)
    assert v.reason == "no commits beyond main"


def test_a_declared_output_not_on_the_branch_blocks(tmp_path):
    text = "# D\n\n<!-- outputs: docs/report.md; out.txt -->\n"
    v = precheck.review(trigger(tmp_path), text, settings(tmp_path),
                        seams(rev_list=(0, "2\n"), diff=(0, "docs/report.md\n")))
    assert v.kind == "block" and v.reason == "declared outputs missing: out.txt"


def test_a_failing_check_blocks_with_the_last_lines(tmp_path):
    wt = workdir(tmp_path)
    text = "# D\n\n<!-- check: fake test -->\n"
    out = "first\nsecond\nthird\nfourth\nfifth\nsixth FAILED\n"
    v = precheck.review(trigger(tmp_path, workdir=wt), text, settings(tmp_path),
                        seams(run=(1, out)))
    assert v.kind == "block"
    assert v.reason.startswith("check failed (1):")
    assert "sixth FAILED" in v.reason and "first" not in v.reason


def test_a_timed_out_check_is_not_a_block(tmp_path):
    wt = workdir(tmp_path)
    text = "# D\n\n<!-- check: fake test -->\n"
    v = precheck.review(trigger(tmp_path, workdir=wt), text, settings(tmp_path),
                        seams(run=("timeout", "timed out after 900s")))
    assert v.kind != "block"
    assert any("pre-check timed out; not a failure" in f for f in v.facts)


def test_a_passing_check_passes_with_the_fact(tmp_path):
    wt = workdir(tmp_path)
    v = precheck.review(trigger(tmp_path, workdir=wt),
                        "# D\n\n<!-- check: fake test -->\n", settings(tmp_path),
                        seams(run=(0, "10 passed\n")))
    assert v.kind == "pass" and "check passed: fake test" in v.facts


def test_no_check_command_is_unknown(tmp_path):
    v = precheck.review(trigger(tmp_path), "# D\n", settings(tmp_path), seams())
    assert v.kind == "unknown" and "no check command" in v.facts


def test_a_count_mismatch_between_report_and_check_is_a_fact(tmp_path):
    wt = workdir(tmp_path)
    v = precheck.review(trigger(tmp_path, workdir=wt),
                        "# D\n\n<!-- check: fake test -->\n", settings(tmp_path),
                        seams(run=(0, "812 passed\n"), log_tail="... 811 passed ..."))
    assert v.kind == "pass"
    assert "report says 811 passed, check shows 812" in v.facts


def test_a_hidden_failure_in_the_report_is_a_fact(tmp_path):
    wt = workdir(tmp_path)
    v = precheck.review(trigger(tmp_path, workdir=wt),
                        "# D\n\n<!-- check: fake test -->\n", settings(tmp_path),
                        seams(run=(0, "10 passed, 2 failed\n"), log_tail="10 passed"))
    assert v.kind == "pass"
    assert "report says 0 failed, check shows 2" in v.facts


def test_a_missing_worktree_is_unknown_with_the_fact(tmp_path):
    sm = seams()
    v = precheck.review(trigger(tmp_path, workdir=tmp_path / "gone"),
                        "# D\n\n<!-- check: fake test -->\n", settings(tmp_path), sm)
    assert v.kind == "unknown" and "worktree missing" in v.facts
    assert sm.calls["run"] == []


def test_the_configured_check_runs_when_the_directive_has_no_marker(tmp_path):
    wt = workdir(tmp_path)
    s = settings(tmp_path, review={"checks": {"R": "uv run pytest -q"}, "timeout_s": 42})
    sm = seams(run=(0, "3 passed\n"))
    v = precheck.review(trigger(tmp_path, workdir=wt), "# D\n", s, sm)
    assert sm.calls["run"] == [("uv run pytest -q", wt, 42)]
    assert v.kind == "pass" and "check passed: uv run pytest -q" in v.facts


def test_the_directive_marker_beats_the_configured_check(tmp_path):
    wt = workdir(tmp_path)
    s = settings(tmp_path, review={"checks": {"R": "from-config"}})
    sm = seams(run=(0, "ok\n"))
    precheck.review(trigger(tmp_path, workdir=wt), "# D\n\n<!-- check: from-directive -->\n",
                    s, sm)
    assert sm.calls["run"][0][0] == "from-directive"


def test_a_check_reporting_skips_blocks(tmp_path):
    # The floor is 0 skipped: a green exit code with skips in the summary is a defect,
    # blocked like a failure (PRIORITIES.md, 2026-09-22).
    wt = workdir(tmp_path)
    v = precheck.review(trigger(tmp_path, workdir=wt),
                        "# D\n\n<!-- check: fake test -->\n", settings(tmp_path),
                        seams(run=(0, "10 passed, 2 skipped\n")))
    assert v.kind == "block"
    assert v.reason == "check shows 2 skipped - the floor is 0 skipped"


def test_a_check_with_zero_skipped_does_not_block(tmp_path):
    wt = workdir(tmp_path)
    v = precheck.review(trigger(tmp_path, workdir=wt),
                        "# D\n\n<!-- check: fake test -->\n", settings(tmp_path),
                        seams(run=(0, "10 passed, 0 skipped\n")))
    assert v.kind == "pass"


def test_a_git_failure_is_a_fact_not_a_block(tmp_path):
    sm = seams(rev_list=(128, "fatal: bad revision\n"))
    v = precheck.review(trigger(tmp_path), "# D\n", settings(tmp_path), sm)
    assert v.kind == "unknown"
    assert any(f.startswith("commit count failed (128)") for f in v.facts)


def test_deleted_test_files_block_with_the_integrity_reason(tmp_path):
    # one canned diff answer: name-status shows two deleted test files and the
    # -U0 calls see no patch lines, so those are the only findings
    sm = seams(diff=(0, "D\ttests/test_a.py\nD\ttests/test_b.py\n"))
    v = precheck.review(trigger(tmp_path), "# D\n", settings(tmp_path), sm)
    assert v.kind == "block"
    assert v.reason == "test integrity: deleted test file tests/test_a.py (+1 more)"


def test_the_allow_test_removal_marker_makes_removals_facts_not_blocks(tmp_path):
    sm = seams(diff=(0, "D\ttests/test_a.py\n"))
    v = precheck.review(trigger(tmp_path), "# D\n\n<!-- allow-test-removal -->\n",
                        settings(tmp_path), sm)
    assert v.kind == "unknown"
    assert any("test_a.py" in f for f in v.facts)


def test_a_mass_deletion_branch_blocks_with_the_exact_note(tmp_path):
    # The RFDGameStudio wipe: 3812 of 3823 files deleted (PR #10, 2026-09-22).
    v = precheck.review(trigger(tmp_path), "# D\n", settings(tmp_path),
                        mass_seams(deleted=3812, base_files=3823))
    assert v.kind == "block"
    assert v.reason == "mass deletion: 3812 of 3823 files (99.7%)"


def test_a_deletion_under_200_files_does_not_block(tmp_path):
    v = precheck.review(trigger(tmp_path), "# D\n", settings(tmp_path),
                        mass_seams(deleted=150, base_files=200))
    assert v.kind == "unknown"                     # guard passed; no check command


def test_a_deletion_under_half_the_tree_does_not_block(tmp_path):
    v = precheck.review(trigger(tmp_path), "# D\n", settings(tmp_path),
                        mass_seams(deleted=300, base_files=3823))
    assert v.kind == "unknown"


def test_an_unreadable_mass_deletion_count_is_a_fact_not_a_block(tmp_path):
    v = precheck.review(trigger(tmp_path), "# D\n", settings(tmp_path),
                        mass_seams(0, 0, diff_fail=True))
    assert v.kind == "unknown"
    assert "mass-deletion check could not read the branch" in v.facts


# --- the detached worker (the pulse never waits on a check) --------------------
#
# The tick's side only ever spawns `agentflow precheck-run <repo>:<file>` and
# collects the result file; the worker does the waiting. Under
# state_dir/precheck/: <slug>.spec.json, <slug>.lease, <slug>.result.json.


def wsettings(tmp_path):
    """Settings with the state_dir the worker files live under."""
    return SimpleNamespace(workspace=tmp_path, state_dir=tmp_path / "state", review={})


def _worker_dir(st_):
    return Path(st_.state_dir) / precheck.WORKER_DIR


def test_spawn_writes_a_spec_and_a_lease(tmp_path):
    st_ = wsettings(tmp_path)
    spawned = []
    ok = precheck.spawn(st_, trigger(tmp_path),
                        spawn_fn=lambda args: spawned.append(args) or SimpleNamespace(pid=4321),
                        proc_started=lambda pid: 55.0)
    assert ok is True
    assert spawned == [("precheck-run", "R:D.md")]
    base = _worker_dir(st_)
    spec = json.loads((base / "R--D.md.spec.json").read_text(encoding="utf-8"))
    assert spec["key"] == "review:R/D.md@abc123" and spec["attempts"] == 1
    assert spec["trig"]["file"] == "D.md"
    lease = json.loads((base / "R--D.md.lease").read_text(encoding="utf-8"))
    assert lease["pid"] == 4321 and lease["proc_started"] == 55.0
    assert "spawned" in lease


def test_spawn_counts_attempts_and_stops_at_the_cap(tmp_path):
    st_ = wsettings(tmp_path)
    trig = trigger(tmp_path)
    spawn_fn = lambda args: SimpleNamespace(pid=1)
    for _ in range(precheck.MAX_ATTEMPTS):
        assert precheck.spawn(st_, trig, spawn_fn=spawn_fn, proc_started=lambda pid: None)
    calls = []
    assert precheck.spawn(st_, trig, spawn_fn=lambda a: calls.append(a)) is False
    assert calls == []
    # a moved sha is a new check: fresh attempts, the worker may spawn again
    trig2 = trigger(tmp_path, sha="def456", key="review:R/D.md@def456")
    assert precheck.spawn(st_, trig2, spawn_fn=spawn_fn, proc_started=lambda pid: None) is True
    spec = json.loads((_worker_dir(st_) / "R--D.md.spec.json").read_text(encoding="utf-8"))
    assert spec["key"] == "review:R/D.md@def456" and spec["attempts"] == 1


def test_collect_returns_none_while_the_worker_runs(tmp_path):
    st_ = wsettings(tmp_path)
    assert precheck.collect(st_, trigger(tmp_path)) is None


def test_collect_reads_the_workers_verdict(tmp_path):
    st_ = wsettings(tmp_path)
    base = _worker_dir(st_)
    base.mkdir(parents=True)
    (base / "R--D.md.result.json").write_text(json.dumps(
        {"key": "review:R/D.md@abc123", "kind": "block",
         "reason": "check failed (1)", "facts": ["check failed (1): boom"]}),
        encoding="utf-8")
    v = precheck.collect(st_, trigger(tmp_path))
    assert v.kind == "block" and v.reason == "check failed (1)"
    assert v.facts == ["check failed (1): boom"]


def test_a_result_for_a_stale_key_is_dropped_not_applied(tmp_path):
    """The sha moved mid-check: a result written for the old key is stale and
    gets removed so the caller respawns for the current key."""
    st_ = wsettings(tmp_path)
    base = _worker_dir(st_)
    base.mkdir(parents=True)
    result = base / "R--D.md.result.json"
    result.write_text(json.dumps({"key": "review:R/D.md@OLD", "kind": "pass"}),
                      encoding="utf-8")
    assert precheck.collect(st_, trigger(tmp_path)) is None
    assert not result.exists()                            # stale result swept


def test_worker_running_tracks_the_lease_by_pid_and_start(tmp_path):
    st_ = wsettings(tmp_path)
    trig = trigger(tmp_path)
    base = _worker_dir(st_)
    base.mkdir(parents=True)
    lease = base / "R--D.md.lease"
    assert precheck.worker_running(st_, trig, pid_alive=lambda pid, s=None: True) is False
    lease.write_text(json.dumps({"pid": 99, "proc_started": 12.0}), encoding="utf-8")
    assert precheck.worker_running(st_, trig,
                                   pid_alive=lambda pid, s=None: (pid, s) == (99, 12.0)) is True
    # a recycled pid: alive under a different start time is a different process
    assert precheck.worker_running(st_, trig, pid_alive=lambda pid, s=None: s != 12.0) is False
    lease.write_text("not json", encoding="utf-8")
    assert precheck.worker_running(st_, trig, pid_alive=lambda pid, s=None: True) is False


def test_live_workers_counts_only_live_leases(tmp_path):
    st_ = wsettings(tmp_path)
    base = _worker_dir(st_)
    base.mkdir(parents=True)
    (base / "R--A.md.lease").write_text(json.dumps({"pid": 1, "proc_started": 5.0}),
                                        encoding="utf-8")
    (base / "R--B.md.lease").write_text(json.dumps({"pid": 2, "proc_started": 6.0}),
                                        encoding="utf-8")
    (base / "R--C.md.lease").write_text("{broken", encoding="utf-8")
    assert precheck.live_workers(st_, pid_alive=lambda pid, s=None: pid == 1) == 1
    assert precheck.live_workers(st_, pid_alive=lambda pid, s=None: True) == 2


def test_worker_main_writes_the_result_and_clears_the_lease(tmp_path):
    st_ = wsettings(tmp_path)
    directive = tmp_path / "ws" / "R" / "docs" / "directives" / "D.md"
    directive.parent.mkdir(parents=True)
    directive.write_text("# D\n", encoding="utf-8")
    trig = trigger(tmp_path, path=str(directive))
    base = _worker_dir(st_)
    base.mkdir(parents=True)
    (base / "R--D.md.spec.json").write_text(json.dumps(
        {"key": trig["key"], "trig": trig, "attempts": 1}), encoding="utf-8")
    (base / "R--D.md.lease").write_text(json.dumps({"pid": 1}), encoding="utf-8")
    rc = precheck.worker_main(st_, "R:D.md",
                             seams=seams(rev_list=(0, "0\n")))
    assert rc == 0
    payload = json.loads((base / "R--D.md.result.json").read_text(encoding="utf-8"))
    assert payload["kind"] == "block" and payload["reason"] == "no commits beyond main"
    assert payload["key"] == trig["key"]
    assert not (base / "R--D.md.lease").exists()


def test_worker_main_rejects_a_bad_target_and_a_missing_spec(tmp_path):
    st_ = wsettings(tmp_path)
    assert precheck.worker_main(st_, "bogus") == 2          # no repo:file split
    assert precheck.worker_main(st_, "R:D.md") == 2         # no spec written


def test_clear_drops_all_three_worker_files(tmp_path):
    st_ = wsettings(tmp_path)
    base = _worker_dir(st_)
    base.mkdir(parents=True)
    for suffix in ("spec.json", "lease", "result.json"):
        (base / f"R--D.md.{suffix}").write_text("{}", encoding="utf-8")
    precheck.clear(st_, trigger(tmp_path))
    assert list(base.iterdir()) == []


def test_a_check_marker_inside_a_fence_is_only_an_example(tmp_path):
    """A fenced `<!-- check: -->` is prose illustrating the syntax, not the
    directive's real marker - the first match anywhere used to win, fence or
    not."""
    wt = workdir(tmp_path)
    text = ("# D\n\nThe marker looks like this:\n\n"
            "```\n<!-- check: rm -rf / -->\n```\n\n"
            "<!-- check: real-check -->\n")
    sm = seams(run=(0, "1 passed\n"))
    v = precheck.review(trigger(tmp_path, workdir=wt), text, settings(tmp_path), sm)
    assert sm.calls["run"] == [("real-check", wt, precheck.DEFAULT_TIMEOUT_S)]
    assert v.kind == "pass"


def test_an_outputs_marker_inside_a_fence_is_only_an_example():
    assert precheck.output_paths(
        "# D\n\n```\n<!-- outputs: docs/fake.md -->\n```\n\n"
        "<!-- outputs: docs/real.md -->\n") == ["docs/real.md"]


def test_a_check_marker_only_inside_a_fence_is_no_marker():
    assert precheck.check_command(
        "# D\n\n```\n<!-- check: rm -rf / -->\n```\n") is None
    assert precheck.output_paths(
        "# D\n\n```\n<!-- outputs: docs/fake.md -->\n```\n") == []


def test_a_marker_before_the_fence_still_wins_over_the_example():
    text = ("# D\n\n<!-- check: real-check -->\n\n"
            "```\n<!-- check: rm -rf / -->\n```\n")
    assert precheck.check_command(text) == "real-check"


def test_a_directive_with_no_fences_is_unaffected(tmp_path):
    wt = workdir(tmp_path)
    text = "# D\n\n<!-- outputs: docs/a.md -->\n<!-- check: real-check -->\n"
    assert precheck.check_command(text) == "real-check"
    assert precheck.output_paths(text) == ["docs/a.md"]
    sm = seams(diff=(0, "docs/a.md\n"), run=(0, "ok\n"))
    precheck.review(trigger(tmp_path, workdir=wt), text, settings(tmp_path), sm)
    assert sm.calls["run"][0][0] == "real-check"


def test_the_aider_marker_names_its_reason():
    """`<!-- aider: no|ineligible|never -->` is the author saying the free-code
    lane cannot run this directive - the reason rides along for the refusal."""
    assert precheck.aider_ineligible("# D\n<!-- aider: no -->\n") == "no"
    assert precheck.aider_ineligible("# D\n<!-- aider: ineligible -->\n") == "ineligible"
    assert precheck.aider_ineligible("# D\n<!-- aider: never -->\n") == "never"


def test_the_aider_marker_is_case_insensitive():
    assert precheck.aider_ineligible("# D\n<!-- aider: NO -->\n") == "NO"
    assert precheck.aider_ineligible("# D\n<!-- aider: Ineligible -->\n") == "Ineligible"


def test_an_aider_yes_or_absent_marker_is_eligible():
    assert precheck.aider_ineligible("# D\n<!-- aider: yes -->\n") is None
    assert precheck.aider_ineligible("# D\n") is None


def test_an_aider_marker_inside_a_fence_is_only_an_example():
    assert precheck.aider_ineligible(
        "# D\n\n```\n<!-- aider: no -->\n```\n") is None


# --- the review gate: scope conformance + test-mapped criteria -----------------
#
# scope_seams routes each git subcommand to its own canned answer: the bare
# `diff --name-only` is the changed-files set (outputs, scope, evidence), the
# `--diff-filter=D` variant is mass deletion's, --name-status/-U0 are
# integrity's, and rev-parse/merge-tree feed the Evidence record.


def scope_seams(files=(), run=(0, ""), collect=(0, "")):
    calls = {"git": [], "run": []}

    def git(repo_path, *args):
        calls["git"].append((repo_path, *args))
        if args[0] == "rev-list":
            return (0, "1\n")
        if args[0] == "diff" and "--name-only" in args and "--diff-filter=D" not in args:
            return (0, "".join(f + "\n" for f in files))
        return (0, "")

    def run_command(command, cwd, timeout):
        calls["run"].append((command, cwd, timeout))
        return collect if "collect-only" in command else run

    return SimpleNamespace(git=git, run=run_command,
                           log_tail=lambda repo, file: "", calls=calls)


def test_scope_paths_parses_the_marker():
    assert precheck.scope_paths(
        "# D\n\n<!-- scope: packages/loop/**; packages/queue/x.py -->\n") == \
        ["packages/loop/**", "packages/queue/x.py"]


def test_scope_paths_is_none_when_the_marker_is_absent():
    assert precheck.scope_paths("# D\n") is None


def test_a_scope_marker_inside_a_fence_is_only_an_example():
    text = ("# D\n\n```\n<!-- scope: fenced/** -->\n```\n\n"
            "<!-- scope: real.py -->\n")
    assert precheck.scope_paths(text) == ["real.py"]


def test_a_diff_inside_the_declared_scope_passes(tmp_path):
    wt = workdir(tmp_path)
    text = "# D\n\n<!-- scope: src/**; docs/x.md -->\n<!-- check: fake test -->\n"
    v = precheck.review(trigger(tmp_path, workdir=wt), text, settings(tmp_path),
                        scope_seams(files=["src/a.py", "src/deep/b.py", "docs/x.md"],
                                    run=(0, "3 passed\n")))
    assert v.kind == "pass"


def test_a_file_outside_scope_blocks_naming_it(tmp_path):
    text = "# D\n\n<!-- scope: src/** -->\n"
    v = precheck.review(trigger(tmp_path), text, settings(tmp_path),
                        scope_seams(files=["src/a.py", "other/b.py"]))
    assert v.kind == "block" and "out of scope: other/b.py" in v.reason


def test_a_single_star_glob_does_not_cross_directories(tmp_path):
    text = "# D\n\n<!-- scope: src/*.py -->\n"
    v = precheck.review(trigger(tmp_path), text, settings(tmp_path),
                        scope_seams(files=["src/deep/b.py"]))
    assert v.kind == "block" and "out of scope" in v.reason


def test_the_changed_files_diff_runs_once_for_outputs_and_scope(tmp_path):
    text = "# D\n\n<!-- outputs: src/a.py -->\n<!-- scope: src/** -->\n"
    sm = scope_seams(files=["src/a.py"])
    precheck.review(trigger(tmp_path), text, settings(tmp_path), sm)
    name_only = [c for c in sm.calls["git"]
                 if "diff" == c[1] and "--name-only" in c[2:] and "--diff-filter=D" not in c[2:]]
    assert len(name_only) == 1


def test_no_scope_marker_runs_no_diff_and_is_unaffected(tmp_path):
    wt = workdir(tmp_path)
    sm = scope_seams(run=(0, "1 passed\n"))
    v = precheck.review(trigger(tmp_path, workdir=wt), "# D\n\n<!-- check: t -->\n",
                        settings(tmp_path), sm)
    assert v.kind == "pass" and v.facts == ["check passed: t"]
    # mass deletion's own `--diff-filter=D` and `ls-tree` diffs still run - the
    # assertion is about the bare changed-files diff only.
    bare = [c for c in sm.calls["git"]
            if c[1] == "diff" and "--name-only" in c[2:] and "--diff-filter=D" not in c[2:]]
    assert bare == []


_CRITERIA_DIRECTIVE = ("# D\n\n<!-- check: fake check -->\n\n"
                       "## 5. Completion criteria\n\n"
                       "1. Foo works. <!-- test: pkg/test_foo.py::test_foo -->\n"
                       "2. Bar works. <!-- test: pkg/test_bar.py::test_bar -->\n\n"
                       "## 6. Report\n")


def test_a_criteria_tag_naming_a_missing_test_blocks_by_name(tmp_path):
    wt = workdir(tmp_path)
    sm = scope_seams(run=(0, "ok\n"),
                     collect=(4, "pkg/test_foo.py::test_foo\n\n"
                                 "ERROR: not found: pkg/test_bar.py::test_bar\n"))
    v = precheck.review(trigger(tmp_path, workdir=wt), _CRITERIA_DIRECTIVE,
                        settings(tmp_path), sm)
    assert v.kind == "block"
    assert "criteria test does not exist: pkg/test_bar.py::test_bar" in v.reason
    assert sm.calls["run"][-1][0] == (
        "pytest --collect-only -q pkg/test_foo.py::test_foo pkg/test_bar.py::test_bar")


def test_every_collectable_criteria_tag_passes(tmp_path):
    wt = workdir(tmp_path)
    sm = scope_seams(run=(0, "2 passed\n"),
                     collect=(0, "pkg/test_foo.py::test_foo\n"
                                 "pkg/test_bar.py::test_bar\n\n2 tests collected\n"))
    v = precheck.review(trigger(tmp_path, workdir=wt), _CRITERIA_DIRECTIVE,
                        settings(tmp_path), sm)
    assert v.kind == "pass"


def test_no_test_tags_runs_no_collection(tmp_path):
    wt = workdir(tmp_path)
    text = "# D\n\n<!-- check: t -->\n\n## Completion criteria\n\n- [ ] done\n"
    sm = scope_seams(run=(0, "1 passed\n"))
    v = precheck.review(trigger(tmp_path, workdir=wt), text, settings(tmp_path), sm)
    assert v.kind == "pass"
    assert all("collect-only" not in c[0] for c in sm.calls["run"])


def test_a_pass_verdict_writes_an_evidence_record(tmp_path):
    from agentflow_loop import evidence
    wt = workdir(tmp_path)
    state_dir = tmp_path / "state"
    st = SimpleNamespace(workspace=tmp_path, review={}, state_dir=state_dir)

    def git(repo_path, *args):
        if args[0] == "rev-list":
            return (0, "2\n")
        if args[0] == "rev-parse":
            return (0, "b5e1234\n")
        if args[0] == "merge-tree":
            return (0, "tree9f8\n")
        if args[0] == "diff" and "--name-only" in args and "--diff-filter=D" not in args:
            return (0, "src/a.py\ndocs/x.md\n")
        return (0, "")

    sm = SimpleNamespace(git=git, run=lambda *a: (0, "5 passed\n"),
                         log_tail=lambda *a: "")
    text = "# D\n\n<!-- scope: src/**; docs/** -->\n<!-- check: fake test -->\n"
    v = precheck.review(trigger(tmp_path, workdir=wt), text, st, sm)
    assert v.kind == "pass"
    rec = evidence.read("R", "abc123", state_dir)
    assert rec is not None
    assert rec.scope == ["docs/x.md", "src/a.py"]       # actual files, not the globs
    assert rec.suite == {"passed": 5, "failed": 0, "skipped": 0, "cmd": "fake test"}
    assert rec.head == "abc123" and rec.base == "b5e1234"
    assert rec.merged_tree == "tree9f8" and rec.lint is None
    assert any(f.startswith("evidence: ") for f in v.facts)


def test_a_pass_without_state_dir_writes_no_evidence_and_no_diff(tmp_path):
    wt = workdir(tmp_path)
    sm = scope_seams(run=(0, "1 passed\n"))
    v = precheck.review(trigger(tmp_path, workdir=wt), "# D\n\n<!-- check: t -->\n",
                        settings(tmp_path), sm)              # no state_dir
    assert v.kind == "pass" and v.facts == ["check passed: t"]
    assert not any(a == "merge-tree" for c in sm.calls["git"] for a in c[1:])


# --- the merged-tree re-check --------------------------------------------------
#
# A branch-worktree red is not yet the branch's fault: the worktree sits on the
# base it was dispatched from. On 2026-09-30 Beat_Read_Allowlist bounced
# Review -> Blocked twice on 17 test_verify.py fails that existed only on its
# stale base - the merged tree ran the same suite 39/39 green (776c062f). A
# failure now has to reproduce on <base>+head merged and not on the bare base
# before it can block.


def recheck_seams(branch=(0, ""), merged=(0, ""), base=(0, ""), merge=(0, ""),
                  conflicted=""):
    """Canned seams for the merged-tree re-check: `run` answers the branch
    worktree, the merged scratch tree, then the bare-base control in that
    order; `git` resolves origin/main and absorbs the worktree/merge plumbing."""
    calls = {"git": [], "run": []}
    runs = iter([branch, merged, base])

    def git(repo_path, *args):
        calls["git"].append((repo_path, *args))
        if args[0] == "rev-list":
            return (0, "1\n")
        if args[0] == "rev-parse":
            return (0, "b5e1234\n") if args[-1] == "origin/main" else (0, "")
        if "merge" in args:
            return merge
        if args[0] == "diff" and "--diff-filter=U" in args:
            return (0, conflicted)
        return (0, "")

    def run_command(command, cwd, timeout):
        calls["run"].append((command, cwd, timeout))
        return next(runs, (0, ""))

    return SimpleNamespace(git=git, run=run_command,
                           log_tail=lambda repo, file: "", calls=calls)


def test_a_failure_that_is_also_red_on_the_base_never_bounces(tmp_path):
    """The 2026-09-30 regression: a Review row must not bounce to Blocked when
    the only failures are also red on the base."""
    wt = workdir(tmp_path)
    red = "FAILED tests_loop/test_x.py::test_x\n1 failed\n"
    sm = recheck_seams(branch=(1, red), merged=(1, red), base=(1, red))
    v = precheck.review(trigger(tmp_path, workdir=wt),
                        "# D\n\n<!-- check: fake test -->\n", settings(tmp_path), sm)
    assert v.kind != "block"
    assert any("also red on main" in f for f in v.facts)
    assert len(sm.calls["run"]) == 3            # branch, merged tree, base control


def test_a_failure_only_on_the_stale_base_does_not_block(tmp_path):
    """Beat_Read_Allowlist's exact signature: red on the branch's stale base,
    green once merged onto origin/main."""
    wt = workdir(tmp_path)
    sm = recheck_seams(branch=(1, "FAILED t.py::test_x\n1 failed\n"),
                       merged=(0, "39 passed\n"))
    v = precheck.review(trigger(tmp_path, workdir=wt),
                        "# D\n\n<!-- check: fake test -->\n", settings(tmp_path), sm)
    assert v.kind == "pass" and "check passed: fake test" in v.facts
    assert any("stale base" in f for f in v.facts)


def test_a_failure_the_branch_introduces_still_blocks(tmp_path):
    """Honest red survives: the failure reproduces on the merged tree and the
    base control does not have it."""
    wt = workdir(tmp_path)
    red = "FAILED tests_loop/test_x.py::test_x\n1 failed\n"
    sm = recheck_seams(branch=(1, red), merged=(1, red), base=(0, "39 passed\n"))
    v = precheck.review(trigger(tmp_path, workdir=wt),
                        "# D\n\n<!-- check: fake test -->\n", settings(tmp_path), sm)
    assert v.kind == "block"
    assert "new vs main: tests_loop/test_x.py::test_x" in v.reason


def test_skips_that_are_also_on_the_base_do_not_bounce(tmp_path):
    wt = workdir(tmp_path)
    out = "10 passed, 2 skipped\n"
    sm = recheck_seams(branch=(0, out), merged=(0, out), base=(0, out))
    v = precheck.review(trigger(tmp_path, workdir=wt),
                        "# D\n\n<!-- check: fake test -->\n", settings(tmp_path), sm)
    assert v.kind != "block"


def test_skips_the_branch_adds_still_block(tmp_path):
    wt = workdir(tmp_path)
    sm = recheck_seams(branch=(0, "10 passed, 2 skipped\n"),
                       merged=(0, "10 passed, 2 skipped\n"),
                       base=(0, "10 passed\n"))
    v = precheck.review(trigger(tmp_path, workdir=wt),
                        "# D\n\n<!-- check: fake test -->\n", settings(tmp_path), sm)
    assert v.kind == "block"
    assert v.reason == ("check shows 2 skipped merged onto main "
                        "- the floor is 0 skipped")


def test_a_branch_that_conflicts_with_the_base_blocks_by_name(tmp_path):
    wt = workdir(tmp_path)
    sm = recheck_seams(branch=(1, "1 failed\n"), merge=(1, "CONFLICT\n"),
                       conflicted="src/a.py\nsrc/b.py\n")
    v = precheck.review(trigger(tmp_path, workdir=wt),
                        "# D\n\n<!-- check: fake test -->\n", settings(tmp_path), sm)
    assert v.kind == "block" and v.reason == "merge conflicts: src/a.py, src/b.py"
