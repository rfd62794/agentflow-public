"""`agentflow pr-precheck`: the free check before an agent spends on a PR."""

import subprocess
from types import SimpleNamespace

from agentflow_loop import pr_precheck as pp

SRC = "packages/loop/agentflow_loop/thing.py"


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def commit(repo, files: dict, msg="c"):
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", msg)


def make_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "t@example.invalid")
    git(repo, "config", "user.name", "t")
    commit(repo, {SRC: "x = 1\n", pp.BASELINE: "# baseline\n",
                  "packages/core/tests_core/test_architecture.py": "def test_ok():\n    pass\n"})
    return repo


def branch(repo, name, files, start="main"):
    git(repo, "checkout", "-q", "-b", name, start)
    commit(repo, files, name)
    git(repo, "checkout", "-q", "main")


def lines(n):
    return "".join(f"v{i} = {i}\n" for i in range(n))


def ok_runner(calls):
    def run(argv, cwd, env):
        calls.append(SimpleNamespace(argv=argv, cwd=cwd, env=env,
                                     files=sorted(p.relative_to(cwd).as_posix()
                                                  for p in cwd.rglob("*.py"))))
        return 0, "1 passed in 0.01s"
    return run


def test_a_clean_branch_passes_and_runs_only_the_tests_present(tmp_path):
    repo = make_repo(tmp_path)
    branch(repo, "feat", {SRC: "x = 2\n"})
    calls = []
    report = pp.precheck(repo, "feat", "main", runner=ok_runner(calls))
    assert report.ok, report.findings
    assert report.behind == 0 and report.tree == "merged"
    assert report.tests_run == ["packages/core/tests_core/test_architecture.py"]
    call, = calls
    assert call.argv[-1] == "packages/core/tests_core/test_architecture.py"
    # the export is the merged tree as plain files, removed afterwards
    assert SRC in call.files and not call.cwd.exists()


def test_the_structural_run_never_inherits_the_callers_pytest_addopts(tmp_path, monkeypatch):
    # An inherited `--basetemp=<the caller's live basetemp>` would be wiped by
    # the nested pytest (the Linux-verify basetemp-wipe cause).
    monkeypatch.setenv("PYTEST_ADDOPTS", "--basetemp=/caller/live/basetemp")
    repo = make_repo(tmp_path)
    branch(repo, "feat", {SRC: "x = 2\n"})
    calls = []
    pp.precheck(repo, "feat", "main", runner=ok_runner(calls))
    call, = calls
    assert "PYTEST_ADDOPTS" not in call.env


def test_an_oversized_changed_file_is_an_error_with_the_fix(tmp_path):
    repo = make_repo(tmp_path)
    branch(repo, "big", {SRC: lines(pp.SIZE_LIMIT)})
    report = pp.precheck(repo, "big", "main", run_tests=False)
    assert not report.ok
    f, = report.findings
    assert f.check == "size" and f"{SRC} is {pp.SIZE_LIMIT} lines" in f.message
    assert "own module" in f.fix and f.blocking


def test_a_baseline_listed_or_test_file_is_not_flagged(tmp_path):
    repo = make_repo(tmp_path)
    branch(repo, "listed", {SRC: lines(700), pp.BASELINE: f"size: {SRC}\n",
                            "packages/loop/tests_loop/test_big.py": lines(700)})
    assert pp.precheck(repo, "listed", "main", run_tests=False).ok


def test_a_conflict_with_the_base_is_an_error_and_tests_use_the_ref_tree(tmp_path):
    repo = make_repo(tmp_path)
    branch(repo, "side", {SRC: "x = 'side'\n"})
    commit(repo, {SRC: "x = 'main'\n"})
    calls = []
    report = pp.precheck(repo, "side", "main", runner=ok_runner(calls))
    assert not report.ok
    assert report.behind == 1 and report.tree == "ref"
    f = report.findings[0]
    assert f.check == "base" and SRC in f.message and "merge main" in f.fix
    assert calls, "structural tests still run, on the branch's own tree"


def test_queue_block_only_conflicts_are_a_warning(tmp_path):
    repo = make_repo(tmp_path)
    q = "docs/directives/D.md"
    commit(repo, {q: "a\n"})
    branch(repo, "q", {q: "branch\n"})
    commit(repo, {q: "main\n"})
    report = pp.precheck(repo, "q", "main", run_tests=False)
    assert report.ok
    assert [f.level for f in report.findings] == ["warn"]


def test_far_behind_is_a_warning_not_an_error(tmp_path):
    repo = make_repo(tmp_path)
    branch(repo, "old", {"other.txt": "o\n"})
    for i in range(3):
        commit(repo, {f"n{i}.txt": "n\n"})
    report = pp.precheck(repo, "old", "main", run_tests=False, max_behind=2)
    assert report.ok and report.behind == 3
    assert report.findings[0].level == "warn" and "3 commits behind" in report.findings[0].message


def test_failing_structural_tests_name_each_failure(tmp_path):
    repo = make_repo(tmp_path)
    branch(repo, "feat", {SRC: "x = 3\n"})

    def failing(argv, cwd, env):
        return 1, ("FAILED packages/core/tests_core/test_architecture.py::test_ok - assert\n"
                   "==== 1 failed in 0.02s ====\n")
    report = pp.precheck(repo, "feat", "main", runner=failing)
    f, = report.findings
    assert f.check == "structural" and "test_architecture.py::test_ok" in f.message
    assert f.blocking                  # a named rule failed in the tree itself


def test_an_unresolvable_ref_is_an_error_not_a_crash(tmp_path):
    repo = make_repo(tmp_path)
    report = pp.precheck(repo, "nope", "main")
    assert not report.ok and "nope does not resolve" in report.findings[0].message


def test_the_scratch_objects_stay_out_of_the_repo_store(tmp_path):
    repo = make_repo(tmp_path)
    branch(repo, "feat", {SRC: "x = 4\n"})
    before = git(repo, "count-objects", "-v")
    pp.precheck(repo, "feat", "main", runner=ok_runner([]))
    assert git(repo, "count-objects", "-v") == before
    assert not list(tmp_path.glob("rfd-merge-*"))


def test_the_cli_exit_code_and_render(tmp_path, capsys):
    repo = make_repo(tmp_path)
    branch(repo, "big", {SRC: lines(650)})
    args = SimpleNamespace(repo=str(repo), ref="big", base="main", test=None,
                           no_tests=True, max_behind=50, json=False)
    assert pp.main(args) == 1
    out = capsys.readouterr().out
    assert out.startswith("pr-precheck big @ ") and "FIX FIRST" in out and "[error] size" in out


def test_a_linked_worktree_reads_the_shared_store(tmp_path):
    """A worktree's git dir has no objects of its own: the scratch alternates
    must point at the common store, or every check reads nothing and passes."""
    repo = make_repo(tmp_path)
    branch(repo, "big", {SRC: lines(650)})
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", "--detach", str(wt), "main")
    calls = []
    report = pp.precheck(wt, "big", "main", runner=ok_runner(calls))
    assert report.tree == "merged"
    assert [f.check for f in report.findings] == ["size"]
    assert report.tests_run and calls


def test_an_unreadable_merge_is_an_error_never_a_pass(tmp_path):
    repo = make_repo(tmp_path)
    branch(repo, "feat", {SRC: "x = 5\n"})

    def broken(r, *args, env=None):
        if args[:1] == ("merge-tree",):
            return 1, "fatal: HEAD - not something we can merge"
        return pp._git(r, *args, env=env)
    report = pp.precheck(repo, "feat", "main", git=broken, run_tests=False)
    assert not report.ok and report.tree == "ref"
    assert report.findings[0].message.startswith("merge-tree failed")


def test_no_structural_targets_in_the_tree_is_a_warning(tmp_path):
    repo = make_repo(tmp_path)
    branch(repo, "feat", {SRC: "x = 6\n"})
    report = pp.precheck(repo, "feat", "main", tests=["packages/nope/test_x.py"],
                         runner=ok_runner([]))
    assert report.ok and report.tests_run == []
    assert [(f.check, f.level) for f in report.findings] == [("structural", "warn")]


def test_a_missing_explicit_test_target_is_an_error(tmp_path, capsys):
    repo = make_repo(tmp_path)
    branch(repo, "feat", {SRC: "x = 7\n"})
    args = SimpleNamespace(repo=str(repo), ref="feat", base="main",
                           test=["packages/nope/test_x.py"], no_tests=False,
                           max_behind=50, json=True)
    assert pp.main(args) == 1
    assert '"ok": false' in capsys.readouterr().out


def test_leading_blank_lines_count_toward_the_limit(tmp_path):
    repo = make_repo(tmp_path)
    branch(repo, "blank", {SRC: "\n" * 10 + lines(pp.SIZE_LIMIT - 10)})
    report = pp.precheck(repo, "blank", "main", run_tests=False)
    assert [f.check for f in report.findings] == ["size"]


def test_a_module_outside_the_ratchet_is_not_measured(tmp_path):
    repo = make_repo(tmp_path)
    branch(repo, "mem", {"packages/memory/agentflow_memory/store.py": lines(700)})
    assert pp.precheck(repo, "mem", "main", run_tests=False).ok


def test_source_dirs_match_the_architecture_test():
    """SOURCE_DIRS is a copy of test_architecture.MODULES' values; read the
    test's own dict so the two cannot drift apart."""
    import ast
    from pathlib import Path
    arch = Path(pp.__file__).resolve().parents[3] / "packages/core/tests_core/test_architecture.py"
    tree = ast.parse(arch.read_text(encoding="utf-8"))
    modules = next(node.value for node in ast.walk(tree)
                   if isinstance(node, ast.Assign)
                   and any(getattr(t, "id", "") == "MODULES" for t in node.targets))
    assert sorted(ast.literal_eval(modules).values()) == sorted(pp.SOURCE_DIRS)


def test_the_real_run_imports_the_exported_code(tmp_path):
    """No fake runner: the structural run imports the branch's module from the
    export (PYTHONPATH first), not whatever the interpreter has installed."""
    repo = make_repo(tmp_path)
    target = "packages/demo/tests_demo/test_where.py"
    branch(repo, "feat", {
        "packages/demo/demomod/__init__.py": "VALUE = 'branch'\n",
        target: ("import os\nfrom pathlib import Path\nimport demomod\n\n\n"
                 "def test_where():\n"
                 "    assert demomod.VALUE == 'branch'\n"
                 "    assert Path(demomod.__file__).resolve().is_relative_to("
                 "Path(os.getcwd()).resolve())\n")})
    report = pp.precheck(repo, "feat", "main", tests=[target])
    assert report.ok, report.findings
    assert report.tests_run == [target]


def test_an_unreadable_tree_fails_closed(tmp_path):
    repo = make_repo(tmp_path)
    branch(repo, "feat", {SRC: "x = 8\n"})

    def blind(r, *args, env=None):
        if args[:2] == ("cat-file", "-t"):
            return 128, "fatal: not a valid object"
        return pp._git(r, *args, env=env)
    report = pp.precheck(repo, "feat", "main", git=blind, runner=ok_runner([]))
    assert not report.ok and "cannot read the merged tree" in report.findings[-1].message
    assert report.tree == ""           # so main() adds no "--test targets" error on top


def test_no_git_dir_refuses_before_merge_tree_can_write(tmp_path):
    repo = make_repo(tmp_path)
    branch(repo, "feat", {SRC: "x = 9\n"})
    seen = []

    def no_gitdir(r, *args, env=None):
        seen.append(args[0])
        if args[:2] == ("rev-parse", "--absolute-git-dir"):
            return 128, "fatal"
        return pp._git(r, *args, env=env)
    report = pp.precheck(repo, "feat", "main", git=no_gitdir, run_tests=False)
    assert not report.ok and "merge-tree" not in seen


def test_a_collection_error_alone_is_not_blocking(tmp_path):
    """An ERROR can be this interpreter's missing dependency, not the branch."""
    repo = make_repo(tmp_path)
    branch(repo, "feat", {SRC: "x = 9\n"})

    def erroring(argv, cwd, env):
        return 2, ("ERROR packages/core/tests_core/test_architecture.py - ImportError\n"
                   "==== 1 error in 0.02s ====\n")
    report = pp.precheck(repo, "feat", "main", runner=erroring)
    f, = report.findings
    assert f.level == "error" and not f.blocking


def test_base_and_read_failures_never_block_a_review(tmp_path):
    repo = make_repo(tmp_path)
    branch(repo, "side", {SRC: "x = 10\n"})
    commit(repo, {SRC: "x = 11\n"})
    report = pp.precheck(repo, "side", "main", run_tests=False)
    assert not report.ok and not any(f.blocking for f in report.findings)


def test_an_unreadable_behind_count_is_an_error_not_zero(tmp_path):
    repo = make_repo(tmp_path)
    branch(repo, "feat", {SRC: "x = 12\n"})

    def mute(r, *args, env=None):
        if args[:1] == ("rev-list",):
            return 0, ""
        return pp._git(r, *args, env=env)
    report = pp.precheck(repo, "feat", "main", git=mute, run_tests=False)
    assert not report.ok and report.findings[0].message.startswith("rev-list failed")


def test_an_early_stop_adds_no_second_test_target_error(tmp_path, capsys):
    repo = make_repo(tmp_path)
    args = SimpleNamespace(repo=str(repo), ref="nope", base="main",
                           test=["packages/nope/test_x.py"], no_tests=False,
                           max_behind=50, json=False)
    assert pp.main(args) == 1
    out = capsys.readouterr().out
    assert "does not resolve" in out and "--test targets" not in out
