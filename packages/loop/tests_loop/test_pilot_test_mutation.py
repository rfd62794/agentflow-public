"""pilot_test_mutation: stub the first public function, prove the tests care.

The injected run_tests never shells out - it stands in for pytest by
reading the scratch tree check() just built (mutant module + generated
conftest + the copied test file) and reporting '1 failed' only when the
copied test file calls the mutated function, the way the real run would
against the stub. Every case also proves the real module file is
byte-identical afterwards and the scratch dir is deleted.
"""

import ast
from pathlib import Path

from agentflow_loop import pilot_test_mutation as mutation

MODULE_SRC = (
    '"""mod."""\n'
    "\n"
    "def _helper():\n"
    "    return 1\n"
    "\n"
    "def add(a, b):\n"
    "    return a + b\n"
    "\n"
    "def mul(a, b):\n"
    "    return a * b\n"
)

VACUOUS = "def test_nothing():\n    pass\n"
REAL = "import mod\n\n\ndef test_add():\n    assert mod.add(1, 2) == 3\n"


def _write(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _worktree(tmp_path, module_src=MODULE_SRC, test_src=VACUOUS):
    wt = tmp_path / "wt"
    _write(wt, "mod.py", module_src)
    _write(wt, "tests_loop/test_mod.py", test_src)
    return wt


def _fake_run_tests(seen):
    """The pytest stand-in: reads the scratch test copy and reports a
    failure iff the test file calls add( - exactly what running it against
    the stubbed mutant would do. Records the mutant text for asserts."""
    def run(cwd, test_path):
        test_path = Path(test_path)
        seen["test_src"] = test_path.read_text(encoding="utf-8")
        mutants = [p for p in test_path.parent.iterdir()
                   if p.suffix == ".py"
                   and p.name not in ("conftest.py", test_path.name)]
        seen["mutant"] = (mutants[0].read_text(encoding="utf-8")
                          if mutants else "")
        seen["conftest"] = (test_path.parent / "conftest.py") \
            .read_text(encoding="utf-8")
        return (1, "1 failed") if "add(" in seen["test_src"] \
            else (0, "1 passed")
    return run


def _asserts_clean(wt: Path, before: bytes):
    assert (wt / "mod.py").read_bytes() == before
    assert not (wt / mutation.SCRATCH_DIR).exists()


def test_vacuous_test_is_rejected(tmp_path):
    wt = _worktree(tmp_path)
    before = (wt / "mod.py").read_bytes()
    ok, reason = mutation.check(wt, "mod.py", "tests_loop/test_mod.py",
                                _fake_run_tests({}))
    assert not ok and "survived" in reason
    _asserts_clean(wt, before)


def test_a_real_test_kills_the_mutant(tmp_path):
    wt = _worktree(tmp_path, test_src=REAL)
    before = (wt / "mod.py").read_bytes()
    seen = {}
    ok, reason = mutation.check(wt, "mod.py", "tests_loop/test_mod.py",
                                _fake_run_tests(seen))
    assert ok and "mutant killed" in reason
    # the scratch module was the mutant: add stubbed, mul untouched
    assert "raise NotImplementedError" in seen["mutant"]
    assert "return a + b" not in seen["mutant"]
    assert "def add(a, b):" in seen["mutant"]
    assert "return a * b" in seen["mutant"]
    # the conftest seeds sys.modules['mod'] before the test imports it
    assert 'sys.modules[\'mod\']' in seen["conftest"]
    _asserts_clean(wt, before)


def test_first_public_function_skips_privates():
    func = mutation.first_public_function(ast.parse(MODULE_SRC))
    assert func.name == "add"


def test_mutated_source_keeps_decorators_and_signature():
    src = ("@decorator\n"
           "def f(a,\n"
           "      b):\n"
           "    return a\n"
           "\n"
           "def g():\n"
           "    return 2\n")
    func = mutation.first_public_function(ast.parse(src))
    out = mutation.mutated_source(src, func)
    assert "@decorator\n" in out
    assert "def f(a,\n      b):\n" in out
    assert "    raise NotImplementedError\n" in out
    assert "return a" not in out
    assert "def g():\n    return 2\n" in out


def test_module_dotted_climbs_packages(tmp_path):
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "pkg/sub/__init__.py", "")
    _write(tmp_path, "pkg/sub/mod.py", "X = 1\n")
    assert mutation.module_dotted(tmp_path / "pkg/sub/mod.py") == "pkg.sub.mod"


def test_module_path_accepts_dotted_names(tmp_path):
    wt = tmp_path / "wt"
    _write(wt, "packages/loop/agentflow_loop/eval_report.py", "X = 1\n")
    found = mutation.module_path(wt, "agentflow_loop.eval_report")
    assert found == wt / "packages/loop/agentflow_loop/eval_report.py"


def test_missing_module_is_rejected(tmp_path):
    wt = _worktree(tmp_path)
    ok, reason = mutation.check(wt, "pkg/gone.py", "tests_loop/test_mod.py",
                                _fake_run_tests({}))
    assert not ok and "not found" in reason


def test_no_public_function_is_rejected(tmp_path):
    wt = _worktree(tmp_path, module_src="def _only():\n    return 1\n")
    ok, reason = mutation.check(wt, "mod.py", "tests_loop/test_mod.py",
                                _fake_run_tests({}))
    assert not ok and "no public function" in reason


def test_unparsable_module_is_rejected(tmp_path):
    wt = _worktree(tmp_path, module_src="def broken(:\n")
    ok, reason = mutation.check(wt, "mod.py", "tests_loop/test_mod.py",
                                _fake_run_tests({}))
    assert not ok and "does not parse" in reason


def test_a_run_without_failures_proves_nothing(tmp_path):
    """rc != 0 alone is not evidence - a collection error means the mutant
    was never exercised, so the check must still fail closed."""
    wt = _worktree(tmp_path, test_src=REAL)
    ok, reason = mutation.check(wt, "mod.py", "tests_loop/test_mod.py",
                                lambda cwd, p: (2, "collected 0 items / 1 error"))
    assert not ok and "no test failure" in reason
