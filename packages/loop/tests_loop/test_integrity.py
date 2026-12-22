"""The test-integrity check reads real diffs from real (temporary) git repos.

Each test builds a repo in tmp_path with a base commit on `main` and the change
on `directive/x` - the same shape the review pre-check inspects. Nothing here
touches a real checkout.
"""

import subprocess
from types import SimpleNamespace

from agentflow_loop import integrity, precheck


def live_git(repo, *args):
    r = subprocess.run(["git", "-C", str(repo), "-c", "user.name=test",
                        "-c", "user.email=test@example.com", *args],
                       capture_output=True, text=True)
    return r.returncode, (r.stdout + r.stderr).strip()


def must_git(repo, *args):
    code, out = live_git(repo, *args)
    assert code == 0, f"git {' '.join(str(a) for a in args)}: {out}"
    return out.strip()


SEAMS = SimpleNamespace(git=live_git)
BASE_TEST = "def test_a():\n    assert True\n"
TWO_TESTS = "def test_a():\n    assert True\n\ndef test_b():\n    assert True\n"
FOUR_ASSERTS = "def test_a():\n    assert a\n    assert b\n    assert c\n    assert d\n"


def make_repo(tmp_path, files=None):
    """A repo with one commit on `main` and a checked-out directive branch."""
    repo = tmp_path / "repo"
    must_git(tmp_path, "init", "-q", "-b", "main", str(repo))
    for path, text in (files or {"tests/test_a.py": BASE_TEST}).items():
        write(repo, path, text)
    commit(repo, "base")
    must_git(repo, "checkout", "-q", "-b", "directive/x")
    return repo


def write(repo, path, text):
    p = repo / path
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def commit(repo, message="branch work"):
    must_git(repo, "add", "-A")
    must_git(repo, "commit", "-q", "-m", message)


def check(repo):
    return integrity.check(repo, "main", "directive/x", SEAMS)


def review(repo, tmp_path, text="# D\n"):
    """The full precheck verdict against the real repo: emptied-file severity
    (Block vs annotate) is decided in precheck.review, so these tests exercise
    it rather than integrity.check."""
    trig = {"kind": "review", "repo": repo.name, "file": "D.md",
            "branch": "directive/x", "base_branch": "main", "sha": "directive/x",
            "key": "review:R/D.md@x", "workdir": str(tmp_path)}
    seams = SimpleNamespace(git=live_git, run=lambda *a: (0, "ok\n"),
                            log_tail=lambda *a: "")
    st = SimpleNamespace(workspace=tmp_path, review={})
    return precheck.review(trig, text, st, seams)


def test_a_clean_branch_that_adds_tests_has_no_findings(tmp_path):
    repo = make_repo(tmp_path)
    write(repo, "tests/test_b.py", "def test_b():\n    assert True\n")
    commit(repo)
    assert check(repo) == []


def test_a_deleted_test_file_is_a_finding(tmp_path):
    repo = make_repo(tmp_path)
    must_git(repo, "rm", "-q", "tests/test_a.py")
    commit(repo)
    assert check(repo) == ["deleted test file tests/test_a.py"]


def test_a_removed_test_function_is_a_finding(tmp_path):
    repo = make_repo(tmp_path, {"tests/test_a.py": TWO_TESTS})
    write(repo, "tests/test_a.py", "def test_a():\n    assert True\n")
    commit(repo)
    assert check(repo) == ["removed tests in tests/test_a.py: test_b"]


def test_a_moved_test_keeps_its_name_and_is_clean(tmp_path):
    # the def line leaves and comes back under the same name: nothing removed
    repo = make_repo(tmp_path, {"tests/test_a.py": TWO_TESTS})
    write(repo, "tests/test_a.py",
          "def test_b():\n    assert True\n\ndef test_a():\n    assert True\n")
    commit(repo)
    assert check(repo) == []


def test_a_renamed_test_file_is_clean(tmp_path):
    repo = make_repo(tmp_path)
    must_git(repo, "mv", "tests/test_a.py", "tests/test_b.py")
    commit(repo)
    assert check(repo) == []


def test_a_new_skip_marker_is_a_finding(tmp_path):
    repo = make_repo(tmp_path)
    write(repo, "tests/test_a.py",
          "import pytest\n\n@pytest.mark.skip\ndef test_a():\n"
          "    assert True\n")
    commit(repo)
    assert check(repo) == ["new skip marker in tests/test_a.py"]


def test_a_skip_marker_with_reason_is_excused(tmp_path):
    # owner ruling 2026-12-09 (register I-02): careful use - the reason is
    # written down in the marker's own call, here on its continuation line.
    repo = make_repo(tmp_path)
    write(repo, "tests/test_a.py",
          "import pytest\n\n@pytest.mark.skipif(\n"
          "    sys.platform == 'win32', reason='POSIX-only path')\n"
          "def test_a():\n    assert True\n")
    commit(repo)
    assert check(repo) == []


def test_a_skip_marker_with_allow_skip_pragma_is_excused(tmp_path):
    # markers with no reason slot (it.skip, bare pytest.skip) carry the
    # justification as an explicit pragma instead.
    repo = make_repo(tmp_path)
    write(repo, "tests/test_a.ts",
          "it.skip('flaky on CI', () => {}); // allow-skip: flake tracked in #1\n")
    commit(repo)
    assert check(repo) == []


def test_a_skipif_wrapped_over_several_lines_is_excused(tmp_path):
    # the an earlier shape: a PowerShell-gated skipif whose reason=
    # sits on the third line of the still-open call.
    repo = make_repo(tmp_path)
    write(repo, "tests/test_a.py",
          "import shutil\nimport pytest\n\n@pytest.mark.skipif(\n"
          "    shutil.which('pwsh') is None\n"
          "    and shutil.which('powershell') is None,\n"
          "    reason='needs PowerShell (pwsh or powershell on PATH)',\n"
          ")\ndef test_a():\n    assert True\n")
    commit(repo)
    assert check(repo) == []


def test_a_python_skip_with_allow_skip_comment_is_excused(tmp_path):
    repo = make_repo(tmp_path)
    write(repo, "tests/test_a.py",
          "import pytest\n\n@pytest.mark.skip  # allow-skip: tracked in #12\n"
          "def test_a():\n    assert True\n")
    commit(repo)
    assert check(repo) == []


BASE_TWO = ("import pytest\n\ndef test_a():\n    assert True\n\n"
            "def test_b():\n    assert True\n")


def test_a_reason_in_a_later_hunk_does_not_excuse_a_bare_marker(tmp_path):
    # -U0 puts the two additions in separate hunks: the reason= line is not
    # the marker's continuation even though it is the next added line.
    repo = make_repo(tmp_path, {"tests/test_a.py": BASE_TWO})
    write(repo, "tests/test_a.py",
          "import pytest\n\n@pytest.mark.skip\ndef test_a():\n    assert True\n\n"
          "def test_b():\n    assert True\n    msg = dict(reason='unrelated')\n")
    commit(repo)
    assert check(repo) == ["new skip marker in tests/test_a.py"]


def test_a_reason_after_a_closed_marker_does_not_excuse_it(tmp_path):
    # contiguous, but the marker opened no call for reason= to belong to.
    repo = make_repo(tmp_path)
    write(repo, "tests/test_a.py",
          "import pytest\n\n@pytest.mark.skip\n"
          "def test_a(opts=dict(reason='unrelated')):\n    assert True\n")
    commit(repo)
    assert check(repo) == ["new skip marker in tests/test_a.py"]


def test_an_empty_reason_is_still_a_finding(tmp_path):
    repo = make_repo(tmp_path)
    write(repo, "tests/test_a.py",
          "import pytest\n\n@pytest.mark.skip(reason='')\n"
          "def test_a():\n    assert True\n")
    commit(repo)
    assert check(repo) == ["new skip marker in tests/test_a.py"]


def test_reason_mentioned_in_a_todo_comment_is_still_a_finding(tmp_path):
    repo = make_repo(tmp_path)
    write(repo, "tests/test_a.py",
          "import pytest\n\n@pytest.mark.skip  # TODO add reason='x' later\n"
          "def test_a():\n    assert True\n")
    commit(repo)
    assert check(repo) == ["new skip marker in tests/test_a.py"]


def test_an_allow_skip_variable_is_not_a_pragma(tmp_path):
    repo = make_repo(tmp_path)
    write(repo, "tests/test_a.py",
          "import pytest\n\nallow_skip = True\n\n@pytest.mark.skipif(allow_skip)\n"
          "def test_a():\n    assert True\n")
    commit(repo)
    assert check(repo) == ["new skip marker in tests/test_a.py"]


def test_an_allow_skip_string_is_not_a_pragma(tmp_path):
    repo = make_repo(tmp_path)
    write(repo, "tests/test_a.ts", "it.skip('allow-skip', () => {});\n")
    commit(repo)
    assert check(repo) == ["new skip marker in tests/test_a.ts"]


def test_a_bare_js_skip_is_still_a_finding(tmp_path):
    repo = make_repo(tmp_path)
    write(repo, "tests/test_a.ts", "it.skip('maybe later', () => {});\n")
    commit(repo)
    assert check(repo) == ["new skip marker in tests/test_a.ts"]


def test_a_masked_test_command_in_any_file_is_a_finding(tmp_path):
    repo = make_repo(tmp_path)
    write(repo, "ci/checks.sh", "uv run pytest -q || true\n")
    commit(repo)
    assert check(repo) == ["masked test command in ci/checks.sh"]


def test_dropping_three_or_more_assertions_is_a_finding(tmp_path):
    repo = make_repo(tmp_path, {"tests/test_a.py": FOUR_ASSERTS})
    write(repo, "tests/test_a.py", "def test_a():\n    assert a\n")
    commit(repo)
    assert check(repo) == [
        "fewer assertions in tests/test_a.py (removed 3, added 0) - review by hand"]


def test_the_assertion_drop_is_ignored_when_a_test_file_was_added(tmp_path):
    repo = make_repo(tmp_path, {"tests/test_a.py": FOUR_ASSERTS})
    write(repo, "tests/test_a.py", "def test_a():\n    assert a\n")
    write(repo, "tests/test_b.py", "def test_b():\n    assert True\n")
    commit(repo)
    assert check(repo) == []


def test_renaming_a_shadowed_duplicate_is_clean_but_dropping_the_last_copy_is_not(tmp_path):
    dup = "def test_a():\n    assert x\n\ndef test_a():\n    assert y\n"
    repo = make_repo(tmp_path, {"tests/test_a.py": dup})
    write(repo, "tests/test_a.py", "def test_a():\n    assert x\n\ndef test_a2():\n    assert y\n")
    commit(repo)
    assert check(repo) == []
    write(repo, "tests/test_a.py", "def test_a2():\n    assert y\n")
    commit(repo)
    assert check(repo) == ["removed tests in tests/test_a.py: test_a"]


def test_emptied_source_blocks(tmp_path):
    """A tracked source file the branch zeroed Blocks the Review row - the
    Copier_Golden_Paths shape: the sandbox refused the delete so the run
    emptied the file instead, and nothing read it afterward."""
    repo = make_repo(tmp_path, {"src/tool.py": "x = 1\n", "docs/guide.md": "g\n"})
    write(repo, "src/tool.py", "")
    commit(repo)
    v = review(repo, tmp_path)
    assert v.kind == "block" and v.reason == "emptied-file: src/tool.py"


def test_emptied_annotate_cases(tmp_path):
    repo = make_repo(tmp_path, {"src/tool.py": "x = 1\n", "docs/guide.md": "g\n"})
    write(repo, "docs/guide.md", "")
    commit(repo)
    v = review(repo, tmp_path)                       # a non-source file annotates
    assert v.kind != "block" and "emptied-file: docs/guide.md" in v.facts
    write(repo, "src/tool.py", "")
    commit(repo)
    v = review(repo, tmp_path, "# D\n\n<!-- emptied-ok: src/tool.py -->\n")
    assert v.kind != "block"                         # declared: annotated, not Blocked
    assert "emptied-file: src/tool.py" in v.facts


def test_emptied_ignores(tmp_path):
    """Empty at base already, or absent at head (a deletion - the mass-deletion
    guard's business): neither is this check's finding."""
    assert integrity.emptied_files(["a.md", "b.py"], {"a.md": 0, "b.py": 40},
                                   {"a.md": 0}) == []
    repo = make_repo(tmp_path, {"src/tool.py": "x = 1\n", "keep.txt": "k\n"})
    must_git(repo, "rm", "-q", "src/tool.py")
    commit(repo)
    v = review(repo, tmp_path)
    assert v.kind != "block"
    assert not any(f.startswith("emptied-file:") for f in v.facts)
