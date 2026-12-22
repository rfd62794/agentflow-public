"""agentflow_loop.affected_tests: a diff mapped to the tests it can reach."""

import subprocess
import sys

from agentflow_loop import affected_tests as at
from agentflow_loop.config import REPO_ROOT


def _tree(root, files):
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return root


BASE = {
    "conftest.py": "from alpha.fixtures import f\n",
    "packages/alpha/alpha/__init__.py": "",
    "packages/alpha/alpha/core.py": "def go():\n    return 1\n",
    "packages/alpha/alpha/leaf.py": "def lazy():\n    from alpha import deep\n    return deep\n",
    "packages/alpha/alpha/deep.py": "X = 1\n",
    "packages/alpha/alpha/fixtures.py": "F = 1\n",
    "packages/alpha/alpha/patched.py": "Y = 1\n",
    "packages/alpha/alpha/orphan.py": "Z = 1\n",
    "packages/alpha/alpha/data.json": "{}\n",
    "packages/alpha/tests_alpha/conftest.py": "from alpha import fixtures\n",
    "packages/alpha/tests_alpha/helper.py": "from alpha.core import go\n",
    "packages/alpha/tests_alpha/test_core.py": "from alpha.core import go\n",
    "packages/alpha/tests_alpha/test_leaf.py": "from alpha import leaf\n",
    "packages/alpha/tests_alpha/test_patch.py":
        "def test_p(monkeypatch):\n    monkeypatch.setattr('alpha.patched.Y', 2)\n",
    "packages/alpha/tests_alpha/data/case.txt": "x\n",
    "packages/beta/beta/__init__.py": "",
    "packages/beta/beta/uses.py": "from alpha.core import go\n",
    "packages/beta/tests_beta/test_uses.py": "import beta.uses\n",
}


def sel(tmp_path, *files, extra=None):
    root = _tree(tmp_path / "r", {**BASE, **(extra or {})})
    return at.select(list(files), root)


def mapped(s):
    """The walk's own targets, without the always-appended guard tests."""
    return sorted(set(s.targets) - set(at._GUARDS))


def test_a_module_selects_its_importers_tests_across_packages(tmp_path):
    s = sel(tmp_path, "packages/alpha/alpha/core.py")
    assert s.code == at.SELECTIVE
    assert mapped(s) == ["packages/alpha/tests_alpha/test_core.py",
                         "packages/beta/tests_beta/test_uses.py"]


def test_a_lazy_import_and_a_dotted_string_are_edges(tmp_path):
    assert mapped(sel(tmp_path, "packages/alpha/alpha/deep.py")) == [
        "packages/alpha/tests_alpha/test_leaf.py"]
    assert mapped(sel(tmp_path / "b", "packages/alpha/alpha/patched.py")) == [
        "packages/alpha/tests_alpha/test_patch.py"]


def test_a_module_a_tests_conftest_loads_selects_that_whole_dir(tmp_path):
    s = sel(tmp_path, "packages/alpha/alpha/fixtures.py",
            extra={"conftest.py": ""})
    assert s.code == at.SELECTIVE and mapped(s) == ["packages/alpha/tests_alpha"]


def test_the_root_conftest_and_package_init_widen(tmp_path):
    assert sel(tmp_path, "packages/alpha/alpha/fixtures.py").code == at.FULL
    s = sel(tmp_path / "b", "packages/alpha/alpha/__init__.py")    # runs for every submodule
    assert s.code == at.FULL                                        # fixtures.py is under it


def test_test_files_helpers_and_fixture_data(tmp_path):
    assert mapped(sel(tmp_path, "packages/alpha/tests_alpha/test_core.py")) == [
        "packages/alpha/tests_alpha/test_core.py"]
    assert mapped(sel(tmp_path / "b", "packages/alpha/tests_alpha/data/case.txt")) == [
        "packages/alpha/tests_alpha"]
    assert mapped(sel(tmp_path / "c", "packages/alpha/tests_alpha/helper.py")) == [
        "packages/alpha/tests_alpha"]                               # nothing imports it


def test_every_doubt_widens_to_full(tmp_path):
    for i, f in enumerate(("pyproject.toml", "uv.lock", "packages/alpha/tests_alpha/conftest.py",
                           "packages/alpha/alpha/orphan.py", "packages/alpha/alpha/data.json",
                           "scripts/check.sh", "packages/loop/agentflow_loop/verify_tier.py",
                           "packages/loop/agentflow_loop/affected_tests.py",
                           "packages/queue/directive_queue_mcp/testing_shard.py",
                           "packages/queue/directive_queue_mcp/shard_drive.py")):
        assert sel(tmp_path / str(i), f).code == at.FULL, f
    assert at.select([], tmp_path).code == at.FULL
    mixed = sel(tmp_path / "m", "packages/alpha/alpha/core.py", "uv.lock")
    assert mixed.code == at.FULL                                    # one wide file wins


def test_inert_docs_have_nothing_to_run(tmp_path):
    assert sel(tmp_path, "docs/notes/x.md", "STATUS.md").code == at.NOTHING
    assert sel(tmp_path / "b", "docs/notes/x.md",
               "packages/alpha/alpha/core.py").code == at.SELECTIVE


def test_a_deleted_test_file_widens_to_full(tmp_path):
    s = sel(tmp_path, "packages/alpha/tests_alpha/test_deleted.py")
    assert s.code == at.FULL
    assert "deleted test" in s.why
    mixed = sel(tmp_path / "b", "packages/alpha/tests_alpha/test_core.py",
                "packages/alpha/tests_alpha/test_deleted.py")
    assert mixed.code == at.FULL


def test_the_cli_speaks_the_exit_contract(tmp_path):
    root = _tree(tmp_path / "r", BASE)
    lst = tmp_path / "files.txt"
    lst.write_text("packages/alpha/alpha/core.py\n")
    env_path = str(REPO_ROOT / "packages" / "loop")
    out = subprocess.run([sys.executable, "-m", "agentflow_loop.affected_tests",
                          "--root", str(root), "--files-from", str(lst)],
                         capture_output=True, text=True, cwd=env_path)
    assert out.returncode == 0, out.stderr
    got = [t for t in out.stdout.split() if t not in at._GUARDS]
    assert got == ["packages/alpha/tests_alpha/test_core.py",
                   "packages/beta/tests_beta/test_uses.py"]
    assert set(at._GUARDS) <= set(out.stdout.split())      # guards ride every narrow run
    missing = subprocess.run([sys.executable, "-m", "agentflow_loop.affected_tests",
                              "--root", str(root), "--files-from", str(tmp_path / "nope")],
                             capture_output=True, text=True, cwd=env_path)
    assert missing.returncode == 10                                 # unreadable list: full


def test_the_tree_scanning_guard_tests_are_always_selected(tmp_path):
    """The import walk cannot reach tests that read the tree (architecture,
    ledger, no-popups, sandbox audits): every narrowed selection appends them."""
    for i, f in enumerate(("packages/alpha/alpha/core.py",
                           "packages/alpha/tests_alpha/test_core.py")):
        s = sel(tmp_path / str(i), f)
        assert s.code == at.SELECTIVE
        assert set(at._GUARDS) <= set(s.targets)
    for g in at._GUARDS:                                   # and they really exist
        assert (REPO_ROOT / g).is_file(), g


def test_this_repo_places_a_leaf_module_narrowly():
    s = at.select(["packages/board/agentflow_board/prs.py"], REPO_ROOT)
    assert s.code == at.SELECTIVE and 0 < len(s.targets)
    assert all(t.startswith("packages/") for t in s.targets)
