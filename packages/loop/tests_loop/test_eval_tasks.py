"""Eval phase 2: harvest a validated task from a real merged change in a synthetic repo,
with the real pytest as the test runner (only the prepare/cleanup seams are dropped)."""

import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import eval_tasks as et
from agentflow_loop import verify
from directive_queue_mcp import queue_block as qb

CMD = f"{sys.executable} -m pytest -q -rA -p no:cacheprovider {{files}}"


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@e",
                           *args], check=True, capture_output=True, text=True).stdout.strip()


def seams():
    return SimpleNamespace(git=verify._git, run=verify._run)


def commit(repo, files, msg):
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", msg)


@pytest.fixture
def repo(tmp_path):
    return make_repo(tmp_path)


def make_repo(tmp_path):
    """A repo whose main carries one merged directive branch that adds `double()` + its test."""
    r = tmp_path / "DemoRepo"
    git(tmp_path, "init", "-q", "-b", "main", str(r))
    st = qb.QueueState("Review", "devin", branch="directive/add-double")
    commit(r, {"calc.py": "def add(a, b):\n    return a + b\n",
               "tests/test_calc.py": "from calc import add\n\n\ndef test_add():\n"
                                     "    assert add(1, 2) == 3\n",
               "conftest.py": "",
               "docs/directives/Add_Double_Directive.md":
                   "# Add double()\n\nAdd `double(x)` to calc.py.\n\n" + qb.render(st) + "\n"},
           "base")
    git(r, "checkout", "-q", "-b", "directive/add-double")
    commit(r, {"calc.py": "def add(a, b):\n    return a + b\n\n\ndef double(x):\n"
                          "    return 2 * x\n",
               "tests/test_calc.py": "from calc import add\n\n\ndef test_add():\n"
                                     "    assert add(1, 2) == 3\n\n\ndef test_double():\n"
                                     "    from calc import double\n    assert double(4) == 8\n"},
           "double")
    git(r, "checkout", "-q", "main")
    git(r, "merge", "--no-ff", "-q", "-m",
        "Merge pull request #7 from rfd62794/directive/add-double", "directive/add-double")
    return r


def test_a_merged_change_becomes_a_validated_task(repo, tmp_path):
    h, files = et.harvest(repo, "HEAD", command=CMD, runs=2, seams=seams())
    assert h.id == "add-double" and h.language == "python"
    assert h.test_files == ["tests/test_calc.py"] and h.solution_files == ["calc.py"]
    assert h.fail_to_pass == ["tests/test_calc.py::test_double"]
    assert h.pass_to_pass == ["tests/test_calc.py::test_add"]
    assert "Add `double(x)`" in files["directive.md"] and "queue:start" not in files["directive.md"]
    assert "def double" in files["reference.patch"] and "test_double" not in files["reference.patch"]
    assert "test_double" in files["test.patch"]
    assert git(repo, "worktree", "list").count("\n") == 0        # the worktree is gone again

    where = et.write(tmp_path / "tasks", h, files)
    task = et.load(where)
    assert task["base_commit"] == h.base_commit and task["suite"] == "capability"
    assert task["check"]["fail_to_pass"] == ["tests/test_calc.py::test_double"]
    assert et.listing(tmp_path / "tasks") == [{"id": "add-double", "repo": "DemoRepo",
                                               "suite": "capability", "family": "",
                                               "contract": "pinned", "f2p": 1, "p2p": 1}]
    with pytest.raises(et.HarvestError, match="already exists"):
        et.write(tmp_path / "tasks", h, files)


def test_a_change_whose_tests_already_passed_is_refused(repo):
    git(repo, "checkout", "-q", "-b", "directive/refactor", "main")
    commit(repo, {"calc.py": "def add(a, b):\n    return b + a\n\n\ndef double(x):\n"
                             "    return x + x\n",
                  "tests/test_calc.py": "from calc import add\n\n\ndef test_add():\n"
                                        "    assert add(2, 1) == 3\n\n\ndef test_double():\n"
                                        "    from calc import double\n    assert double(4) == 8\n"},
           "refactor")
    with pytest.raises(et.HarvestError, match="could not tell solved from unsolved"):
        et.harvest(repo, "HEAD", command=CMD, runs=1, seams=seams(),
                   directive="docs/directives/Add_Double_Directive.md")


def test_flaky_tests_are_dropped_never_kept(repo):
    calls = {"n": 0}

    def run(command, cwd, timeout):
        calls["n"] += 1
        if calls["n"] == 1:                                      # base + tests
            return 1, "FAILED tests/test_calc.py::test_double\nPASSED tests/test_calc.py::test_add"
        flaky = "PASSED" if calls["n"] % 2 else "FAILED"
        return 0, ("PASSED tests/test_calc.py::test_double\nPASSED tests/test_calc.py::test_add\n"
                   f"{flaky} tests/test_calc.py::test_timing")
    h, _ = et.harvest(repo, "HEAD", runs=3, seams=SimpleNamespace(git=verify._git, run=run))
    assert h.fail_to_pass == ["tests/test_calc.py::test_double"]
    assert h.dropped_flaky == ["tests/test_calc.py::test_timing"]


def test_refusals_name_the_reason(repo):
    git(repo, "checkout", "-q", "-b", "directive/tests-only", "main")
    commit(repo, {"tests/test_more.py": "def test_x():\n    assert True\n"}, "tests only")
    with pytest.raises(et.HarvestError, match="tests only"):
        et.harvest(repo, "HEAD", command=CMD, seams=seams())
    git(repo, "checkout", "-q", "-b", "directive/ts", "main")
    commit(repo, {"src/a.ts": "export const a = 1\n", "src/a.test.ts": "it('a', () => {})\n"},
           "ts")
    with pytest.raises(et.HarvestError, match="phase 2b"):
        et.harvest(repo, "HEAD", command=CMD, seams=seams())


def test_parse_results_reads_pytest_ra_lines():
    out = ("PASSED tests/a.py::test_x\nFAILED tests/a.py::test_y - AssertionError\n"
           "ERROR tests/b.py::test_z\n1 failed, 1 passed")
    assert et.parse_results(out) == {"tests/a.py::test_x": "PASSED",
                                     "tests/a.py::test_y": "FAILED",
                                     "tests/b.py::test_z": "ERROR"}


def test_the_helpers_eval_review_reuses_are_unchanged(repo, tmp_path):
    """eval_review.harvest_case reuses directive_text + the same git diff --binary
    extraction; this pins that eval_tasks' own behavior did not move under it."""
    from agentflow_loop import eval_review as rv
    base, head = git(repo, "rev-parse", "HEAD^1"), git(repo, "rev-parse", "HEAD^2")
    text = et.directive_text(repo, base, head, "test", verify._git,
                             explicit="docs/directives/Add_Double_Directive.md")
    assert "Add `double(x)`" in text and "queue:start" not in text   # still strips the queue
    tasks_dir = tmp_path / "rt"
    (tasks_dir / "c").mkdir(parents=True)
    (tasks_dir / "c" / "findings.toml").write_text(
        f'id = "c"\nrepo = "DemoRepo"\nbase_commit = "{base}"\nhead_commit = "{head}"\n'
        'directive = "docs/directives/Add_Double_Directive.md"\n', encoding="utf-8")
    rv.harvest_case(repo, tasks_dir / "c")                       # writes directive.md +
    written = (tasks_dir / "c" / "directive.md").read_text(encoding="utf-8")
    assert written == text                                       # identical text to eval_tasks'
    assert "def double" in (tasks_dir / "c" / "change.patch").read_text(encoding="utf-8")


def test_queue_block_stripping_ignores_a_prose_mention_of_the_marker():
    """2026-09-27: an unanchored _QUEUE_BLOCK_RE started matching at a prose mention of
    the marker (e.g. quoted in backticks), and everything between that mention and the
    real end marker - real directive instructions - silently dropped out of the
    harvested task. directive_text runs every read through this regex; test it directly
    since a full harvest() setup is not needed to prove the anchoring."""
    text = (
        "# Add double(x)\n\n"
        "The queue block is delimited by `<!-- queue:start -->`/`<!-- queue:end -->`.\n\n"
        "## Scope\n\nImplement `double(x)` and keep this sentence.\n\n"
        "<!-- queue:start -->\n## Queue\n\n| Status | Done |\n<!-- queue:end -->\n"
    )
    out = et._QUEUE_BLOCK_RE.sub("\n", text).rstrip() + "\n"
    assert "keep this sentence" in out
    # The prose mention itself must survive untouched (that's the point of the fix) -
    # it is the one place "queue:start"/"queue:end" legitimately still appear. What
    # must be gone is the REAL block: its heading and table row.
    assert out.count("queue:start") == 1 and out.count("queue:end") == 1
    assert "## Queue" not in out and "| Status | Done |" not in out


def test_a_change_that_adds_an_empty_file_harvests(tmp_path):
    """Test that harvest works on Windows when the merged change adds an empty file.

    Regression test for: on Windows, Path.write_text() translates "\n" to "\r\n".
    A diff header for a NEW EMPTY FILE has no ---/+++ lines, so git apply parses the
    path from the "diff --git a/x b/x" line, and the trailing "\r" breaks it.
    Before the fix, this fails with: error: git diff header lacks filename information
    """
    r = tmp_path / "DemoRepo"
    git(tmp_path, "init", "-q", "-b", "main", str(r))
    st = qb.QueueState("Review", "devin", branch="directive/add-pkg-init")
    commit(r, {"calc.py": "def add(a, b):\n    return a + b\n",
               "tests/test_calc.py": "from calc import add\n\n\ndef test_add():\n"
                                     "    assert add(1, 2) == 3\n",
               "conftest.py": "",
               "docs/directives/Add_Package_Init_Directive.md":
                   "# Add package init\n\nAdd `pkg/__init__.py`.\n\n" + qb.render(st) + "\n"},
           "base")
    git(r, "checkout", "-q", "-b", "directive/add-pkg-init")
    # Add empty __init__.py alongside the normal changes
    commit(r, {"calc.py": "def add(a, b):\n    return a + b\n\n\ndef double(x):\n"
                          "    return 2 * x\n",
               "tests/test_calc.py": "from calc import add\n\n\ndef test_add():\n"
                                     "    assert add(1, 2) == 3\n\n\ndef test_double():\n"
                                     "    from calc import double\n    assert double(4) == 8\n",
               "pkg/__init__.py": ""},  # Empty file
           "double-with-init")
    git(r, "checkout", "-q", "main")
    git(r, "merge", "--no-ff", "-q", "-m",
        "Merge pull request #8 from rfd62794/directive/add-pkg-init", "directive/add-pkg-init")

    # Should not raise HarvestError on Windows
    h, files = et.harvest(r, "HEAD", command=CMD, runs=1, seams=seams())
    assert h.id == "add-pkg-init" and h.language == "python"
    assert "pkg/__init__.py" in files["reference.patch"]


def test_a_failed_worktree_remove_still_clears_the_directory(repo, capsys):
    """A `git worktree remove` failure used to leave the whole tree on disk with no
    trace - `worktree prune` only clears git's own metadata. Now the failure is
    named on stderr and the directory is taken down directly."""
    seen = {}
    real_git = verify._git

    def fake_git(cwd, *args):
        if args[:2] == ("worktree", "add"):
            code, out = real_git(cwd, *args)
            tree = Path(args[4])                        # worktree add ... -f <tree> <base>
            (tree / "marker.txt").write_text("still here", encoding="utf-8")
            seen["tree"] = tree
            return code, out
        if args[:2] == ("worktree", "remove"):
            return 128, "fatal: the directory is locked"
        return real_git(cwd, *args)

    h, _ = et.harvest(repo, "HEAD", command=CMD, runs=1,
                      seams=SimpleNamespace(git=fake_git, run=verify._run))
    tree = seen["tree"]
    assert not tree.exists()
    err = capsys.readouterr().err
    assert "eval: worktree remove left" in err and str(tree) in err
    assert h.fail_to_pass == ["tests/test_calc.py::test_double"]   # harvest still finished


def test_the_harvest_worktree_lands_next_to_the_repo_not_tmpdir(repo, tmp_path, monkeypatch):
    """A dispatched env splits pytest's basetemp (outside the checkout) from
    TMPDIR (.devin-scratch inside it): a worktree mkdtemp'd under TMPDIR for a
    repo under basetemp makes the git subprocess cross the sandbox boundary
    ("not a git repository: (NULL)" - Room_Mentions run, 2026-10-02). The
    throwaway dir must be a sibling of the repo it serves. tempfile.tempdir is
    pinned aside so the not-under-TMPDIR check stays real when basetemp itself
    sits under %TEMP%."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(elsewhere))
    seen = {}
    real_git = verify._git

    def fake_git(cwd, *args):
        if args[:2] == ("worktree", "add"):
            seen["tree"] = Path(args[4])                 # worktree add ... -f <tree> <base>
        return real_git(cwd, *args)

    et.harvest(repo, "HEAD", command=CMD, runs=1,
               seams=SimpleNamespace(git=fake_git, run=verify._run))
    tree = seen["tree"]
    assert tree.parent == repo.resolve().parent
    assert Path(tempfile.gettempdir()) not in tree.resolve().parents
