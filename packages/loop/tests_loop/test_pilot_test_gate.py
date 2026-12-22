"""pilot_test_gate: the acceptance gate's cases on a temp repo tree.

tmp_path holds the "worktree" - a plain directory tree standing in for a
directive worktree. The injected `git` fake diffs that tree against a byte
snapshot taken at 'base' time, so the gate's name-status/porcelain parsing
and its pass/fail order run for real without a subprocess: the gate and
the mutation step never shell out in tests (git and pytest are injected).
`run_tests` and `mutation` are fakes for the same reason.
"""

from pathlib import Path

from agentflow_loop import pilot_test_gate as gate

MODULE = "pkg/mod.py"
MODULE_SRC = "def add(a, b):\n    return a + b\n"
TEST_REL = "tests_loop/test_mod.py"
TEST_SRC = "import mod\n\n\ndef test_add():\n    assert mod.add(1, 2) == 3\n"


def _snapshot(repo: Path) -> dict:
    return {p.relative_to(repo).as_posix(): p.read_bytes()
            for p in repo.rglob("*") if p.is_file()}


def _write(repo: Path, rel: str, text: str) -> None:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _git_for(base: dict, porcelain: str = ""):
    """The injected git seam: `diff --name-status <base>` answered by
    comparing the current tree to the snapshot dict; `status --porcelain`
    answered with a canned string ("" = clean)."""
    def git(cwd, *args):
        if args[0] == "diff":
            current = _snapshot(Path(cwd))
            lines = []
            for path in sorted(set(base) | set(current)):
                if path not in base:
                    lines.append(f"A\t{path}")
                elif path not in current:
                    lines.append(f"D\t{path}")
                elif base[path] != current[path]:
                    lines.append(f"M\t{path}")
            return 0, "\n".join(lines)
        if args[0] == "status":
            return 0, porcelain
        return 0, ""
    return git


def _base_repo(tmp_path):
    repo = tmp_path / "repo"
    _write(repo, MODULE, MODULE_SRC)
    _write(repo, "README.md", "demo\n")
    return repo, _snapshot(repo)


def _run_tests(ok=True, calls=None):
    def run(cwd, test_path):
        if calls is not None:
            calls.append(Path(test_path).name)
        return (0, "3 passed") if ok else (1, "1 failed - boom")
    return run


def _mutation(ok=True, seen=None):
    def mutation(worktree, module, test_file, run_tests):
        if seen is not None:
            seen["module"] = module
            seen["test_file"] = test_file
        return ok, "mutant killed" if ok else "mutant survived"
    return mutation


def test_passes_on_exactly_one_new_test_file(tmp_path):
    repo, base = _base_repo(tmp_path)
    _write(repo, TEST_REL, TEST_SRC)
    calls, seen = [], {}
    passed, reason = gate.check(repo, "BASESHA", MODULE,
                                git=_git_for(base),
                                run_tests=_run_tests(True, calls),
                                mutation=_mutation(True, seen))
    assert passed, reason
    assert calls == ["test_mod.py"]
    assert seen["module"] == MODULE
    assert seen["test_file"] == TEST_REL
    assert "ok:" in reason


def test_untracked_new_test_file_counts_via_porcelain(tmp_path):
    """An added-but-never-committed test file shows as '??' in status, not
    in the name-status diff - the gate still reads it as the one addition."""
    repo, base = _base_repo(tmp_path)
    _write(repo, TEST_REL, TEST_SRC)

    def git(cwd, *args):
        if args[0] == "diff":
            return 0, ""
        if args[0] == "status":
            return 0, f"?? {TEST_REL}\n"
        return 0, ""

    passed, reason = gate.check(repo, "BASESHA", MODULE, git=git,
                                run_tests=_run_tests(), mutation=_mutation())
    assert passed, reason


def test_rejects_a_source_edit(tmp_path):
    repo, base = _base_repo(tmp_path)
    _write(repo, TEST_REL, TEST_SRC)
    _write(repo, MODULE, "def add(a, b):\n    return a + b + 0\n")
    passed, reason = gate.check(repo, "BASESHA", MODULE, git=_git_for(base),
                                run_tests=_run_tests(), mutation=_mutation())
    assert not passed and MODULE in reason and "modifies" in reason


def test_rejects_a_delete(tmp_path):
    repo, base = _base_repo(tmp_path)
    _write(repo, TEST_REL, TEST_SRC)
    (repo / "README.md").unlink()
    passed, reason = gate.check(repo, "BASESHA", MODULE, git=_git_for(base),
                                run_tests=_run_tests(), mutation=_mutation())
    assert not passed and "deletes" in reason and "README.md" in reason


def test_rejects_two_new_test_files(tmp_path):
    repo, base = _base_repo(tmp_path)
    _write(repo, TEST_REL, TEST_SRC)
    _write(repo, "tests_loop/test_more.py", TEST_SRC)
    passed, reason = gate.check(repo, "BASESHA", MODULE, git=_git_for(base),
                                run_tests=_run_tests(), mutation=_mutation())
    assert not passed and "2 new files" in reason


def test_rejects_no_new_file(tmp_path):
    repo, base = _base_repo(tmp_path)
    passed, reason = gate.check(repo, "BASESHA", MODULE, git=_git_for(base),
                                run_tests=_run_tests(), mutation=_mutation())
    assert not passed and "no new test file" in reason


def test_rejects_a_new_file_outside_tests(tmp_path):
    repo, base = _base_repo(tmp_path)
    _write(repo, "pkg/helper.py", "X = 1\n")
    passed, reason = gate.check(repo, "BASESHA", MODULE, git=_git_for(base),
                                run_tests=_run_tests(), mutation=_mutation())
    assert not passed and "tests*" in reason


def test_rejects_a_non_python_file_under_tests(tmp_path):
    repo, base = _base_repo(tmp_path)
    _write(repo, "tests_loop/notes.md", "hi\n")
    passed, reason = gate.check(repo, "BASESHA", MODULE, git=_git_for(base),
                                run_tests=_run_tests(), mutation=_mutation())
    assert not passed and "tests*" in reason


def test_rejects_when_new_tests_fail(tmp_path):
    repo, base = _base_repo(tmp_path)
    _write(repo, TEST_REL, TEST_SRC)
    passed, reason = gate.check(repo, "BASESHA", MODULE, git=_git_for(base),
                                run_tests=_run_tests(ok=False),
                                mutation=_mutation())
    assert not passed and "new tests fail" in reason


def test_rejects_when_mutation_check_fails(tmp_path):
    repo, base = _base_repo(tmp_path)
    _write(repo, TEST_REL, TEST_SRC)
    passed, reason = gate.check(repo, "BASESHA", MODULE, git=_git_for(base),
                                run_tests=_run_tests(),
                                mutation=_mutation(ok=False))
    assert not passed and "mutation check failed" in reason


def test_fails_closed_when_git_diff_fails(tmp_path):
    repo, _base = _base_repo(tmp_path)

    def git(cwd, *args):
        return 128, "fatal: bad revision"

    passed, reason = gate.check(repo, "BASESHA", MODULE, git=git,
                                run_tests=_run_tests(), mutation=_mutation())
    assert not passed and "git diff" in reason
