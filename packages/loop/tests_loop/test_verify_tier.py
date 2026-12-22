"""verify_tier: the pure eligibility gate - conservative, fail-closed.

Every rule doubt resolves to "full": a protected repo, an unreadable or empty
diff, a binary `-` numstat line, any held path, and the verification or
queue-write machinery itself - a scoped run can never prove the checker.
"""

import os
import shlex
import subprocess
import sys
from types import SimpleNamespace

from agentflow_loop import merge_ready, verify_tier
from agentflow_loop.verify import DEFAULT_SUITE


def classify(files, numstat=None, repo="work", declared=None, guard_tests=None):
    """tier_for() over a file list; numstat defaults to one small line each."""
    if numstat is None:
        numstat = "".join(f"1\t1\t{f}\n" for f in files)
    return verify_tier.tier_for(files, numstat, repo, declared=declared,
                                guard_tests=guard_tests)


def test_a_small_single_package_diff_classifies_targeted():
    r = classify(["packages/loop/agentflow_loop/foo.py",
                  "packages/loop/tests_loop/test_foo.py"])
    assert r.tier == "targeted"
    assert r.suite == f"{DEFAULT_SUITE} packages/loop/tests_loop"


def test_the_targeted_suite_unions_guard_tests_without_covered_duplicates():
    """Guard tests are repo-wide invariants: they ride every targeted run,
    while a guard already inside the package test dir is not collected twice."""
    guards = ["packages/core/tests_core/test_architecture.py",
              "packages/loop/tests_loop/test_cli_lazy.py",
              "packages/loop/tests_loop/test_no_popups.py"]
    r = classify(["packages/core/agentflow_core/foo.py"], guard_tests=guards)
    assert r.tier == "targeted"
    assert r.suite == (f"{DEFAULT_SUITE} packages/core/tests_core "
                       "packages/loop/tests_loop/test_cli_lazy.py "
                       "packages/loop/tests_loop/test_no_popups.py")
    r = classify(["packages/loop/agentflow_loop/foo.py"], guard_tests=guards)
    assert r.suite == (f"{DEFAULT_SUITE} packages/loop/tests_loop "
                       "packages/core/tests_core/test_architecture.py")


def test_conventional_guard_tests_are_discovered_in_test_dirs(tmp_path):
    """The no-config convention: popup, architecture/ratchet and CLI help
    guards living in a tests/ or tests_<pkg>/ directory are repo guards."""
    guards = ["packages/core/tests_core/test_architecture.py",
              "packages/loop/tests_loop/test_cli_lazy.py",
              "packages/loop/tests_loop/test_no_popups.py",
              "tests/test_no_popups.py"]
    for rel in guards + ["packages/loop/tests_loop/test_unrelated.py"]:
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("def test_x():\n    pass\n", encoding="utf-8")
    assert verify_tier.discovered_guard_tests(tmp_path) == sorted(guards)


def test_configured_guard_tests_are_per_repo():
    """[verify.guard_tests] maps a repo name to extra pytest targets; another
    repo's entry never leaks into this one. A flat list is workspace-wide."""
    settings = SimpleNamespace(verify={"guard_tests": {
        "work": ["packages/guard/tests_guard.py::test_invariant"],
        "other": ["packages/other/tests_other/test_no_popups.py"],
    }})
    assert verify_tier.configured_guard_tests("work", settings) == [
        "packages/guard/tests_guard.py::test_invariant"]
    assert verify_tier.configured_guard_tests("other", settings) == [
        "packages/other/tests_other/test_no_popups.py"]
    assert verify_tier.configured_guard_tests("third", settings) == []
    flat = SimpleNamespace(verify={"guard_tests": ["tests/test_invariant.py"]})
    for repo in ("work", "other", "third"):
        assert verify_tier.configured_guard_tests(repo, flat) == [
            "tests/test_invariant.py"]
    nested = SimpleNamespace(verify={"guard_tests": {
        "work": {"tests": ["tests/test_nested.py"]}}})
    assert verify_tier.configured_guard_tests("work", nested) == [
        "tests/test_nested.py"]


def test_configured_guards_key_on_the_repo_name_not_the_checkout_folder(tmp_path):
    """A junction or worktree checkout can carry any folder name: classify()
    keys the per-repo table on the repo name it was handed."""
    checkout = tmp_path / "wt-feat-123"
    checkout.mkdir()
    settings = SimpleNamespace(verify={"guard_tests": {
        "work": ["packages/custom/tests_custom/test_guard.py"]}})

    def git(repo_root, *args):
        if args[:2] == ("diff", "--name-only"):
            return 0, "packages/core/agentflow_core/foo.py\n"
        if args[:2] == ("diff", "--numstat"):
            return 0, "4\t2\tpackages/core/agentflow_core/foo.py\n"
        return 0, ""

    tier, cmd, _ = verify_tier.classify(git, checkout, "work", "origin/main",
                                        "abc", settings=settings)
    assert tier == "targeted"
    assert cmd == (f"{DEFAULT_SUITE} packages/core/tests_core "
                   "packages/custom/tests_custom/test_guard.py")


def test_guards_are_read_from_the_verified_head_tree(tmp_path):
    """The suite runs the head's tree, so guards come from `git ls-tree` on
    the head ref: a guard only on disk in the lane checkout is not named, a
    guard only in the head is. The checkout is the fallback when the tree
    cannot be listed."""
    repo = tmp_path / "work"
    stale = repo / "packages/loop/tests_loop/test_no_popups.py"
    stale.parent.mkdir(parents=True)
    stale.write_text("def test_x():\n    pass\n", encoding="utf-8")
    tree = ("packages/core/agentflow_core/foo.py\n"
            "packages/queue/tests_queue/test_cli_lazy.py\n"
            "packages/queue/tests_queue/sub/test_no_popups.py\n"
            "tests/test_architecture.py\n")
    calls = []

    def git(repo_root, *args):
        calls.append(args)
        if args[:2] == ("diff", "--name-only"):
            return 0, "packages/core/agentflow_core/foo.py\n"
        if args[:2] == ("diff", "--numstat"):
            return 0, "4\t2\tpackages/core/agentflow_core/foo.py\n"
        if args[:3] == ("ls-tree", "-r", "--name-only"):
            return 0, tree
        return 0, ""

    empty = SimpleNamespace(verify={})
    tier, cmd, _ = verify_tier.classify(git, repo, "work", "origin/main",
                                        "abc", settings=empty)
    assert ("ls-tree", "-r", "--name-only", "abc") in calls
    assert tier == "targeted"
    assert cmd == (f"{DEFAULT_SUITE} packages/core/tests_core "
                   "packages/queue/tests_queue/test_cli_lazy.py "
                   "tests/test_architecture.py")
    assert verify_tier.head_guard_tests(lambda *a: (128, ""), repo, "x") is None
    assert verify_tier.head_guard_tests(lambda *a: (0, ""), repo, "x") is None


def test_the_test_only_suite_unions_guard_tests_too():
    """test-only is the other scoped pytest lane: the same non-optional
    invariants ride it, still deduplicated inside the touched test dir."""
    r = classify(["packages/core/tests_core/test_foo.py"],
                 guard_tests=["packages/core/tests_core/test_architecture.py",
                              "packages/loop/tests_loop/test_no_popups.py"])
    assert r.tier == "test-only"
    assert r.suite == (f"{DEFAULT_SUITE} packages/core/tests_core "
                       "packages/loop/tests_loop/test_no_popups.py")


def test_classify_unions_discovered_and_configured_guard_tests(tmp_path, monkeypatch):
    """The lane-facing gate, not only the pure helper: a targeted command
    carries the repo's conventional guards plus this repo's configured ones."""
    repo = tmp_path / "work"
    guard = repo / "packages/loop/tests_loop/test_no_popups.py"
    guard.parent.mkdir(parents=True)
    guard.write_text("def test_x():\n    pass\n", encoding="utf-8")
    settings = SimpleNamespace(verify={"guard_tests": {
        "work": ["packages/custom/tests_custom/test_guard.py"]}})
    monkeypatch.setattr("agentflow_loop.config.load", lambda: settings)

    def git(repo_root, *args):
        if args[:2] == ("diff", "--name-only"):
            return 0, "packages/core/agentflow_core/foo.py\n"
        if args[:2] == ("diff", "--numstat"):
            return 0, "4\t2\tpackages/core/agentflow_core/foo.py\n"
        return 0, ""

    tier, cmd, _ = verify_tier.classify(git, repo, "work", "origin/main", "abc")
    assert tier == "targeted"
    assert cmd == (f"{DEFAULT_SUITE} packages/core/tests_core "
                   "packages/loop/tests_loop/test_no_popups.py "
                   "packages/custom/tests_custom/test_guard.py")


def test_the_status_md_row_is_tolerated_beside_package_files():
    r = classify(["STATUS.md", "packages/loop/agentflow_loop/foo.py"])
    assert r.tier == "targeted"
    assert classify(["packages/queue/directive_queue_mcp/other.py",
                     "STATUS.md"]).tier == "targeted"


def test_a_diff_spanning_two_packages_is_full():
    r = classify(["packages/loop/agentflow_loop/foo.py",
                  "packages/queue/directive_queue_mcp/other.py"])
    assert r.tier == "full"


def test_repo_root_and_held_paths_are_full():
    for f in ("pyproject.toml", "packages/loop/pyproject.toml", "uv.lock",
              "package.json", ".github/workflows/ci.yml", "packages/web/app.ts",
              "lib.py"):
        assert classify([f]).tier == "full", f


def test_the_checkers_own_machinery_is_always_full():
    """A scoped run cannot prove the checker: verify*/integrity/merge_ready/
    safe_merge/evidence/precheck* and the queue-write files always get full."""
    for f in ("packages/loop/agentflow_loop/verify.py",
              "packages/loop/agentflow_loop/verify_lane.py",
              "packages/loop/agentflow_loop/verify_ledger.py",
              "packages/loop/agentflow_loop/verify_tier.py",
              "packages/loop/agentflow_loop/integrity.py",
              "packages/loop/agentflow_loop/merge_ready.py",
              "packages/loop/agentflow_loop/safe_merge.py",
              "packages/loop/agentflow_loop/evidence.py",
              "packages/loop/agentflow_loop/precheck.py",
              "packages/queue/directive_queue_mcp/queue_block.py",
              "packages/queue/directive_queue_mcp/queue_state.py",
              "packages/queue/directive_queue_mcp/store.py",
              "packages/queue/directive_queue_mcp/service.py",
              "packages/queue/directive_queue_mcp/gates.py",
              "packages/queue/directive_queue_mcp/sandbox.py",
              "packages/queue/directive_queue_mcp/testing_shard.py",
              "packages/queue/directive_queue_mcp/testing_metrics.py",
              "packages/queue/directive_queue_mcp/shard_drive.py",
              "packages/queue/directive_queue_mcp/shard_record.py",
              "tools/shard/shard.py"):
        assert classify([f]).tier == "full", f


def test_the_size_bounds_are_exclusive():
    files = [f"packages/loop/agentflow_loop/f{i}.py" for i in range(10)]
    assert classify(files).tier == "full"              # 10 files is over
    assert classify(files[:9]).tier == "targeted"      # 9 is under
    assert classify(["packages/loop/agentflow_loop/foo.py"],
                    numstat="300\t200\tpackages/loop/agentflow_loop/foo.py\n"
                    ).tier == "full"                                    # 500 lines is over
    assert classify(["packages/loop/agentflow_loop/foo.py"],
                    numstat="299\t200\tpackages/loop/agentflow_loop/foo.py\n"
                    ).tier == "targeted"                                # 499 is under


def test_a_binary_numstat_line_counts_as_over():
    r = classify(["packages/loop/agentflow_loop/blob.png"],
                 numstat="-\t-\tpackages/loop/agentflow_loop/blob.png\n")
    assert r.tier == "full"


def test_an_unreadable_or_empty_diff_is_full():
    assert classify([]).tier == "full"
    assert verify_tier.tier_for(["packages/loop/agentflow_loop/foo.py"], None,
                                "work").tier == "full"    # the diff failed
    assert classify(["packages/loop/agentflow_loop/foo.py"],
                    numstat="").tier == "full"
    assert classify(["packages/loop/agentflow_loop/foo.py"],
                    numstat="garbage\n").tier == "full"


def test_docs_only_diffs_classify_docs():
    r = classify(["docs/notes/t.txt", "STATUS.md", "docs/notes/n.md",
                  "README.md", "CHANGELOG.md"])
    assert r.tier == "docs" and r.suite == ""
    # ... but one code or config file in the mix takes it back to full
    assert classify(["docs/notes/n.md", "agentflow.toml"]).tier == "full"


def test_a_provably_zero_behavior_docs_diff_classifies_skip():
    """`skip`: docs/**, STATUS.md and root *.md/*.txt with no directive file
    to lint earn NO suite run at all (change-classes directive item 3)."""
    for files in (["docs/notes/n.md"], ["STATUS.md"], ["README.md"],
                  ["docs/notes/n.md", "CHANGELOG.md", "STATUS.md"]):
        r = classify(files)
        assert r.tier == "skip" and r.suite == "", files
    # a directive file keeps docs - the lint has real targets
    assert classify(["docs/notes/n.md",
                     "docs/directives/X.md"]).tier == "docs"
    # and a .md/.txt under a package (a prompt def, a README the code could
    # read) is runtime text, never docs-shaped: it gets a real suite
    assert classify(["packages/loop/README.txt"]).tier not in ("docs", "skip")


def test_a_tests_only_diff_scopes_to_the_owning_package():
    """`test-only`: diff confined to tests_/tests/fixtures runs scoped pytest
    on the owning package's test dir only - never the source suite."""
    r = classify(["packages/loop/tests_loop/test_foo.py",
                  "packages/loop/tests_loop/conftest.py"])
    assert r.tier == "test-only"
    assert r.suite == f"{DEFAULT_SUITE} packages/loop/tests_loop"
    # several touched test dirs each get their own pytest target
    r = classify(["packages/loop/tests_loop/test_foo.py",
                  "packages/queue/tests_queue/test_bar.py"])
    assert r.suite == f"{DEFAULT_SUITE} packages/loop/tests_loop " \
                      "packages/queue/tests_queue"
    # STATUS.md rides along; a source file or a stray test file outside the
    # test dirs fails closed
    assert classify(["STATUS.md",
                     "packages/loop/tests_loop/test_foo.py"]).tier == "test-only"
    assert classify(["packages/loop/agentflow_loop/foo.py",
                     "packages/loop/tests_loop/test_foo.py"]).tier == "targeted"
    assert classify(["packages/loop/agentflow_loop/test_stray.py"]).tier \
        == "targeted"


def test_a_protected_repo_is_always_full(monkeypatch):
    monkeypatch.setattr(merge_ready, "PROTECTED",
                        {"ProtectedApp", "ProtectedLists"})
    for repo in ("ProtectedApp", "ProtectedLists"):
        assert classify(["docs/x.md"], repo=repo).tier == "full"
        assert classify(["packages/loop/agentflow_loop/foo.py"],
                        repo=repo).tier == "full"


def test_resolve_tier_runs_the_weaker_of_requested_and_eligible():
    assert verify_tier.resolve_tier("targeted", "targeted") == "targeted"
    assert verify_tier.resolve_tier("docs", "docs") == "docs"
    assert verify_tier.resolve_tier("docs", "targeted") == "targeted"
    assert verify_tier.resolve_tier("full", "targeted") == "full"     # a full ask
    assert verify_tier.resolve_tier("targeted", "full") == "full"     # an ineligible diff
    assert verify_tier.resolve_tier("targeted", "docs") == "full"     # no suite for it
    assert verify_tier.resolve_tier("garbage", "targeted") == "full"  # unknown = full


def test_resolve_tier_accepts_the_change_class_names_as_ceilings():
    """`agentflow verify request --tier` takes the class names; each resolves
    through its floor and an unknown name can never weaken the outcome."""
    assert verify_tier.resolve_tier("skip", "skip") == "skip"
    assert verify_tier.resolve_tier("skip", "docs") == "docs"      # diff decides above
    assert verify_tier.resolve_tier("patch", "docs") == "docs"     # patch floors at docs
    assert verify_tier.resolve_tier("patch", "targeted") == "targeted"
    assert verify_tier.resolve_tier("patch", "full") == "full"
    assert verify_tier.resolve_tier("feature", "docs") == "full"   # a full ask
    assert verify_tier.resolve_tier("full", "skip") == "full"
    assert verify_tier.resolve_tier("scaffold", "targeted") == "full"
    assert verify_tier.resolve_tier("test-only", "test-only") == "test-only"
    assert verify_tier.resolve_tier("test-only", "targeted") == "targeted"
    assert verify_tier.resolve_tier("typo-class", "skip") == "full"  # never weaker


def test_the_declared_class_combines_with_the_diffs_own_verdict():
    """The effective tier is the stricter of the class floor and the diff -
    the directive's own acceptance cases."""
    assert classify(["docs/notes/n.md"], declared="patch").tier == "docs"
    assert classify(["docs/directives/X.md"], declared="patch").tier == "docs"
    assert classify(["packages/loop/agentflow_loop/foo.py"],
                    declared="docs").tier == "targeted"
    assert classify(["lib.py"], declared="docs").tier == "full"
    assert classify(["docs/notes/n.md"], declared="full").tier == "full"
    assert classify(["docs/notes/n.md"], declared="feature").tier == "full"
    assert classify(["docs/notes/n.md"], declared="skip").tier == "skip"
    # declared skip cannot dodge a directive file's lint or a code diff
    assert classify(["docs/directives/X.md"], declared="skip").tier == "docs"
    assert classify(["packages/loop/agentflow_loop/foo.py"],
                    declared="skip").tier == "targeted"
    # declared test-only on a tests diff scopes it; on a diff that cannot
    # supply test dirs the floor has no suite - full, never a weaker run
    r = classify(["packages/loop/tests_loop/test_foo.py"], declared="test-only")
    assert r.tier == "test-only" and "tests_loop" in r.suite
    assert classify(["docs/notes/n.md"], declared="test-only").tier == "full"
    # scaffold's floor always resolves its own smoke check
    assert classify(["docs/notes/n.md"], declared="scaffold").tier == "scaffold"
    # and an unknown or misspelled class floors at full, never weaker
    for bad in ("patchh", "Feature", "everything", ""):
        assert classify(["docs/notes/n.md"], declared=bad).tier in ("full",
                                                                  "skip"), bad


def test_the_protected_path_override_beats_every_shape_and_class():
    """A held path forces full BEFORE the docs/test/skip shapes and any
    declaration - the class is intent, the path is reality (item 6)."""
    for declared in (None, "skip", "patch", "docs"):
        assert classify(["docs/notes/n.md", "AGENTS.md"],
                        declared=declared).tier == "full", declared
    assert classify(["docs/notes/n.md", "docs/COLLABORATION.md"]).tier == "full"
    assert classify(["packages/loop/tests_loop/test_foo.py", "RULES.md"],
                    declared="test-only").tier == "full"


def test_classify_turns_git_output_into_a_tier_and_command(tmp_path):
    def git(repo, *args):
        if args[:2] == ("diff", "--name-only"):
            return 0, "packages/loop/agentflow_loop/foo.py\n"
        if args[:2] == ("diff", "--numstat"):
            return 0, "4\t2\tpackages/loop/agentflow_loop/foo.py\n"
        return 0, ""
    tier, cmd, files = verify_tier.classify(git, tmp_path, "work", "origin/main", "abc")
    assert (tier, files) == ("targeted", ["packages/loop/agentflow_loop/foo.py"])
    assert cmd == f"{DEFAULT_SUITE} packages/loop/tests_loop"
    # a docs diff resolves the scoped lint module, not a pytest line
    def docs_git(repo, *args):
        if args[:2] == ("diff", "--name-only"):
            return 0, "docs/directives/D.md\n"
        if args[:2] == ("diff", "--numstat"):
            return 0, "4\t2\tdocs/directives/D.md\n"
        return 0, ""
    tier, cmd, _ = verify_tier.classify(docs_git, ".", "work", "origin/main", "abc")
    # the lane's own interpreter, never `uv run`: the suite's cwd is the TARGET
    # repo's worktree, whose venv has no agentflow_loop (PokeAgent__91a6a1e9fa2c)
    assert tier == "docs"
    assert cmd == (f"{verify_tier._cmdline(sys.executable)} -m agentflow_loop.lint_scope "
                   "docs/directives/D.md")
    # a zero-behavior diff resolves skip with no suite at all
    def skip_git(repo, *args):
        if args[:2] == ("diff", "--name-only"):
            return 0, "docs/notes/n.md\n"
        if args[:2] == ("diff", "--numstat"):
            return 0, "4\t2\tdocs/notes/n.md\n"
        return 0, ""
    tier, cmd, _ = verify_tier.classify(skip_git, ".", "work", "origin/main", "abc")
    assert (tier, cmd) == ("skip", None)
    # a scaffold-declared diff resolves the interpreter's byte-compile sweep
    tier, cmd, _ = verify_tier.classify(skip_git, ".", "work", "origin/main",
                                        "abc", declared="scaffold")
    assert tier == "scaffold"
    assert cmd == f"{verify_tier._cmdline(sys.executable)} {verify_tier.SCAFFOLD_CHECK}"
    # a failed diff is unanalyzable: full, and verify()'s own resolution
    def dead_git(repo, *args):
        return 1, "boom"
    tier, cmd, files = verify_tier.classify(dead_git, ".", "work", "origin/main", "abc")
    assert (tier, cmd, files) == ("full", None, [])


def _docs_git(name_only, numstat=None):
    def git(repo, *args):
        if args[:2] == ("diff", "--name-only"):
            return 0, name_only
        if args[:2] == ("diff", "--numstat"):
            return 0, numstat if numstat is not None else \
                "".join(f"1\t1\t{f}\n" for f in name_only.splitlines() if f.strip())
        return 0, ""
    return git


def test_docs_tier_command_is_scoped_to_own_directives():
    """The docs tier runs lint_scope over the diff's own directive files -
    docs-shaped non-directives ride along but are never passed as targets."""
    name_only = "docs/directives/Own.md\ndocs/notes/n.md\n" \
        "docs/directives/Two.md\nREADME.md\n"
    tier, cmd, files = verify_tier.classify(
        _docs_git(name_only), ".", "work", "origin/main", "abc")
    assert tier == "docs"
    assert cmd == (f"{verify_tier._cmdline(sys.executable)} -m agentflow_loop.lint_scope "
                   "docs/directives/Own.md docs/directives/Two.md")


def test_docs_tier_without_directives_has_no_paths():
    """A docs-shaped diff that is not provably zero-behavior and carries no
    directive file gets the bare module command, which exits 0 - nothing for
    the directive lint to judge (the integrity check still runs)."""
    tier, cmd, _ = verify_tier.classify(
        _docs_git("docs/notes/n.txt\n"), ".", "work", "origin/main", "abc")
    assert (tier, cmd) == ("docs",
                           f"{verify_tier._cmdline(sys.executable)} -m agentflow_loop.lint_scope")
    assert verify_tier.DOCS_SUITE == "uv run agentflow lint --all"   # doc constant


def test_targeted_and_full_suites_unchanged(tmp_path):
    """With no guard tests present, targeted still resolves the package suite
    and full still defers to verify()."""
    def pkg_git(repo, *args):
        if args[:2] == ("diff", "--name-only"):
            return 0, "packages/loop/agentflow_loop/foo.py\n"
        if args[:2] == ("diff", "--numstat"):
            return 0, "4\t2\tpackages/loop/agentflow_loop/foo.py\n"
        return 0, ""
    tier, cmd, _ = verify_tier.classify(pkg_git, tmp_path, "work", "origin/main", "abc")
    assert (tier, cmd) == ("targeted", f"{DEFAULT_SUITE} packages/loop/tests_loop")
    def root_git(repo, *args):
        if args[:2] == ("diff", "--name-only"):
            return 0, "lib.py\n"
        if args[:2] == ("diff", "--numstat"):
            return 0, "1\t1\tlib.py\n"
        return 0, ""
    tier, cmd, _ = verify_tier.classify(root_git, ".", "work", "origin/main", "abc")
    assert (tier, cmd) == ("full", None)


WIN_EXE = r"C:\Program Files\AgentFlow Tools\.venv\Scripts\pythonw.exe"
POSIX_EXE = "/opt/agent flow/.venv/bin/python"


def _docs_cmd(monkeypatch, exe, windows):
    monkeypatch.setattr(sys, "executable", exe)
    monkeypatch.setattr(verify_tier, "_windows", lambda: windows)
    tier, cmd, _ = verify_tier.classify(
        _docs_git("docs/directives/Own.md" + chr(10)), ".", "work",
        "origin/main", "abc")
    assert tier == "docs"
    return cmd


def test_docs_tier_command_windows_has_no_posix_single_quotes(monkeypatch):
    """Regression (AgentFlow__89b7a8106fcb, WinError 2): on Windows the suite
    string reaches CreateProcess verbatim, so shlex.quote's single quotes
    became part of the interpreter's file name. The command must carry
    CreateProcess quoting, a spaced path included."""
    cmd = _docs_cmd(monkeypatch, WIN_EXE, True)
    assert "'" not in cmd
    assert cmd == (f'"{WIN_EXE}" -m agentflow_loop.lint_scope '
                   "docs/directives/Own.md")
    plain = r"C:\Github\AgentFlow\.venv\Scripts\pythonw.exe"
    assert _docs_cmd(monkeypatch, plain, True).startswith(
        plain + " -m agentflow_loop.lint_scope ")


def test_docs_tier_command_posix_keeps_shlex_quoting(monkeypatch):
    cmd = _docs_cmd(monkeypatch, POSIX_EXE, False)
    assert shlex.split(cmd) == [POSIX_EXE, "-m", "agentflow_loop.lint_scope",
                                "docs/directives/Own.md"]


def test_scaffold_tier_command_windows_quotes_the_interpreter(monkeypatch):
    monkeypatch.setattr(sys, "executable", WIN_EXE)
    monkeypatch.setattr(verify_tier, "_windows", lambda: True)
    _, cmd, _ = verify_tier.classify(
        _docs_git("docs/notes/n.md" + chr(10)), ".", "work", "origin/main", "abc",
        declared="scaffold")
    assert cmd.startswith(f'"{WIN_EXE}" -m compileall')
    assert "'" not in cmd


def test_cmdline_executes_the_way_the_lane_runs_it():
    """The built string must really run on THIS platform, executed as
    verify_setup_env._run does: on nt the string goes to CreateProcess
    verbatim, on POSIX it is shlex.split (no skip marker: both paths run)."""
    cmd = verify_tier._cmdline(sys.executable, "-c", "print('ok')")
    argv = cmd if os.name == "nt" else shlex.split(cmd)
    done = subprocess.run(argv, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, (cmd, done.stdout, done.stderr)
    assert "ok" in done.stdout


# ---- Verify_Lane_Width P1: the closed classifier (3.1.1) -------------------


def _git_files(*paths):
    return _docs_git("".join(f"{p}\n" for p in paths))


def test_classify_returns_full_for_every_hold_path_whatever_the_shape():
    for path in ("AGENTS.md", "requirements.txt", "docs/COLLABORATION.md",
                 ".github/workflows/x.md", ".github/PULL_REQUEST_TEMPLATE.md"):
        tier, _cmd, _ = verify_tier.classify(_git_files("docs/notes/n.md", path),
                                             ".", "work", "origin/main", "abc")
        if merge_ready.hold_reason([path]):
            assert tier == "full", path
        assert tier not in ("docs", "skip"), path


def test_tier_for_checks_held_and_machinery_before_the_docs_shape():
    assert classify(["AGENTS.md"]).tier == "full"
    assert classify(["requirements.txt"]).tier == "full"
    assert classify(["docs/COLLABORATION.md"]).tier == "full"
    assert classify(["docs/notes/n.md",
                     "packages/loop/agentflow_loop/verify_tier.py"]).tier == "full"


def test_a_rename_out_of_packages_into_docs_resolves_full():
    """--no-renames: a moved runtime file shows its deleted old path too."""
    seen = []

    def git_for(target):
        def git(repo, *args):
            seen.append(args)
            if args[:2] == ("diff", "--name-only"):
                assert "--no-renames" in args
                return 0, f"packages/x/foo.py\n{target}\n"
            if args[:2] == ("diff", "--numstat"):
                assert "--no-renames" in args
                return 0, f"0\t5\tpackages/x/foo.py\n5\t0\t{target}\n"
            return 0, ""
        return git
    for target in ("docs/notes/foo.py", "docs/directives/foo.py",
                   "docs/notes/foo.md", "docs/directives/foo.md"):
        tier, _cmd, _ = verify_tier.classify(git_for(target), ".", "work",
                                             "origin/main", "abc")
        assert tier not in ("docs", "skip"), target
    assert sum(1 for a in seen if a[0] == "diff") == 8


def test_docs_shape_is_exact_case_and_md_txt_only():
    for path in ("docs/NOTES/x.md", "Docs/notes/x.md", "readme.md",
                 "docs/notes/foo.py", "docs/notes/data.json",
                 "docs/VERIFY.md", "docs/superpowers/specs/s.md"):
        assert not verify_tier._docs_shaped(path), path
        assert classify([path]).tier not in ("docs", "skip"), path
    for path in ("docs/notes/x.md", "docs/directives/D.md", "docs/notes/a/b.txt",
                 "README.md", "CHANGELOG.md", "STATUS.md"):
        assert verify_tier._docs_shaped(path), path


def test_no_runtime_md_or_txt_in_the_repo_is_docs_shaped():
    """Every .md/.txt under packages/, .devin/ and .claude/ plus the named
    runtime files - personas, prompt defs, SKILL.md - is never docs-shaped."""
    root = __import__("pathlib").Path(__file__).resolve().parents[3]
    found = []
    for top in ("packages", ".devin", ".claude"):
        for suffix in ("*.md", "*.txt"):
            found += [p.relative_to(root).as_posix()
                      for p in (root / top).rglob(suffix)] if (root / top).exists() else []
    found.append("docs/repo_manager_prompt.md")
    assert len(found) > 10
    bad = [p for p in found if verify_tier._docs_shaped(p)]
    assert bad == []
    assert all(verify_tier.runtime_doc(p) for p in found)


def test_docs_globs_may_only_narrow_the_default():
    lines = []
    assert verify_tier.narrow_globs(["**/*.md"], lines.append) is None
    assert lines and "ignored" in lines[0]
    assert verify_tier.narrow_globs(None) is None
    globs = verify_tier.narrow_globs(["docs/notes/**", "packages/**", "*.md"],
                                     lines.append)
    assert globs == ("docs/notes/**",)
    r = verify_tier.tier_for(["docs/directives/D.md"], "1\t1\tdocs/directives/D.md\n",
                             "work", docs_globs=globs)
    assert r.tier == "full"
    r = verify_tier.tier_for(["docs/notes/n.md"], "1\t1\tdocs/notes/n.md\n",
                             "work", docs_globs=globs)
    assert r.tier == "skip"
    # a widen attempt can never make a non-default path docs-shaped
    assert not verify_tier._docs_shaped("packages/a/x.md", ("**/*.md",))


def test_an_empty_unreadable_mixed_machinery_or_protected_diff_is_still_full(monkeypatch):
    assert classify([]).tier == "full"
    assert classify(["docs/notes/n.md", "lib.py"]).tier == "full"
    assert classify(["packages/loop/agentflow_loop/merge_ready.py"]).tier == "full"
    assert verify_tier.tier_for(["packages/a/b.py"], None, "work").tier == "full"
    monkeypatch.setattr(merge_ready, "PROTECTED", {"Locked"})
    assert classify(["docs/notes/n.md"], repo="Locked").tier == "full"


def test_resolve_tier_honors_tier_mode():
    assert verify_tier.resolve_tier("full", "docs") == "full"          # legacy floor
    assert verify_tier.resolve_tier("full", "docs", tier_mode="auto") == "docs"
    assert verify_tier.resolve_tier("full", "skip", tier_mode="auto") == "skip"
    assert verify_tier.resolve_tier("full", "docs", tier_mode="force-full") == "full"
    assert verify_tier.resolve_tier("docs", "docs", tier_mode="docs") == "docs"
    assert verify_tier.resolve_tier("targeted", "docs", tier_mode="targeted") == "full"
    assert verify_tier.resolve_tier("full", "docs", tier_mode="bogus") == "full"
