"""The free-lane test-writer pilot's mutation check (Free_Lane_Test_Writer_Pilot).

A new test file that passes no matter what the module does proves nothing -
`def test_it(): pass` under a tests* directory sails through a tests-only
gate. The mutation step is the cheap proof the file is real: stub the
module's first public function, re-run only the new test file, and require
at least one failure.

Mechanics: the module is parsed with ast; the first top-level def whose name
does not start with '_' has its whole body replaced with
`raise NotImplementedError` in a SCRATCH COPY. The real file is never
written. The scratch copy lives in <worktree>/.devin-scratch/
pilot-test-mutation/ next to a copy of the new test file and a generated
conftest.py that pre-seeds sys.modules[<dotted module>] with the mutant
(and sets it on the parent package, for `from pkg import mod` imports), so
the injected test run exercises the stub, not the real code. The scratch
directory is deleted in a finally whether the run passes, fails or raises.

The pytest run arrives through the injected `run_tests(cwd, test_path) ->
(rc, output)` seam - the same seam the gate uses - so this module never
shells out under test. default_run_tests is the live seam the pilot's
controller step uses.

Known blind spots, kept honest rather than hidden:

- The mutant only exercises the FIRST public function. A test file that
  covers only later functions reads as vacuous (a false reject); a test
  that swallows NotImplementedError on purpose passes the stub run (a
  false accept).
- Only top-level defs are targets. A module whose API is class methods has
  no public function and the check reports exactly that - fail closed.
- The run is judged on pytest's "N failed" summary text. A run that dies
  at collection (rc=2, no 'failed') does NOT count as the test being real
  - the mutant never got imported, so nothing was proven either way.
- sys.modules pre-seeding is bypassed by a test that loads the module by
  file location (importlib from a path) instead of by name.
"""

from __future__ import annotations

import ast
import os
import re
import shutil
import subprocess
from pathlib import Path

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

#: Scratch tree root inside the pilot worktree (gitignored). Deleted after
#: every check, pass or fail.
SCRATCH_DIR = ".devin-scratch/pilot-test-mutation"

#: pytest's own "N failed" summary is the only evidence accepted - a nonzero
#: exit alone (collection error, interrupted run) proves nothing.
_FAILED_RE = re.compile(r"\b(\d+) failed\b")

#: The conftest written into the scratch dir. Seeding sys.modules before the
#: test module imports is what makes `import pkg.mod` / `from pkg import mod`
#: resolve to the mutant; the setattr covers `from pkg import mod` when the
#: parent's __init__ never bound the submodule attribute itself.
_CONFTEST = '''\
import importlib.util
import sys
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    {dotted!r}, Path(__file__).with_name({filename!r}))
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
sys.modules[{dotted!r}] = _mod
_parent, _, _leaf = {dotted!r}.rpartition(".")
if _parent:
    try:
        setattr(__import__(_parent), _leaf, _mod)
    except Exception:
        pass
'''


def default_run_tests(cwd, test_path) -> tuple[int, str]:
    """The live seam: `uv run pytest -q <test_path>` in the worktree. The
    scratch test lives outside the repo's test dirs, so its own generated
    conftest.py (in the same directory) is what does the seeding."""
    try:
        r = subprocess.run(
            ["uv", "run", "pytest", "-q", str(test_path)], cwd=str(cwd),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL, timeout=300, creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return -1, str(exc)
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def module_path(worktree, module) -> Path | None:
    """Resolve `module` to a file under the worktree. Accepts a repo-relative
    path (`packages/loop/agentflow_loop/eval_report.py`, the shape the
    Auto_untested-module directives carry in their names), an absolute path,
    or a dotted name (`agentflow_loop.eval_report`) resolved under
    packages/*/ then the tree root."""
    worktree = Path(worktree)
    p = Path(module)
    candidates = [p] if p.is_absolute() else [worktree / module]
    if not p.is_absolute() and p.suffix != ".py" and "." in str(module):
        rel = str(module).replace(".", "/") + ".py"
        candidates += sorted(worktree.glob(f"packages/*/{rel}"))
        candidates.append(worktree / rel)
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def module_dotted(path) -> str:
    """The dotted import name of a module file: climb parents while
    __init__.py exists. packages/loop/agentflow_loop/eval_report.py ->
    agentflow_loop.eval_report; a bare script -> its stem."""
    parts = [Path(path).stem]
    parent = Path(path).parent
    while (parent / "__init__.py").is_file():
        parts.append(parent.name)
        parent = parent.parent
    return ".".join(reversed(parts))


def first_public_function(tree: ast.Module):
    """The first top-level def (sync or async) whose name does not start with
    '_'. Class bodies are not descended into - a method is not 'the module's
    function'."""
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                and not node.name.startswith("_"):
            return node
    return None


def mutated_source(source: str, func) -> str:
    """The module source with func's body (decorators and signature kept)
    replaced by a single `raise NotImplementedError` at the original body's
    indentation, in the file's own line-ending style."""
    lines = source.splitlines(keepends=True)
    start = func.body[0].lineno - 1
    end = func.body[-1].end_lineno
    nl = "\r\n" if "\r\n" in source else "\n"
    stub = " " * func.body[0].col_offset + "raise NotImplementedError" + nl
    return "".join(lines[:start] + [stub] + lines[end:])


def _write_scratch(scratch: Path, mpath: Path, dotted: str,
                   mutant: str, test_file: Path) -> Path:
    """Mutant module + generated conftest + the new test file, flat in the
    scratch dir; returns the scratch test path to hand to run_tests."""
    scratch.mkdir(parents=True, exist_ok=True)
    (scratch / mpath.name).write_text(mutant, encoding="utf-8")
    (scratch / "conftest.py").write_text(
        _CONFTEST.format(dotted=dotted, filename=mpath.name),
        encoding="utf-8")
    dest = scratch / Path(test_file).name
    shutil.copyfile(test_file, dest)
    return dest


def check(worktree, module, test_file, run_tests=None) -> tuple[bool, str]:
    """(killed, reason). `killed` is True only when the run against the
    stubbed module ends with at least one test failure - the literal proof
    the new file's tests reach into the module.

    `test_file` is the new test file's path (repo-relative or absolute);
    `run_tests(cwd, test_path) -> (rc, output)` is the injected seam."""
    run_tests = run_tests or default_run_tests
    worktree = Path(worktree)
    mpath = module_path(worktree, module)
    if mpath is None:
        return False, f"module {module!r} not found under the worktree"
    try:
        source = mpath.read_text(encoding="utf-8")
    except OSError as exc:
        return False, f"cannot read module {mpath}: {exc}"
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return False, f"module {mpath} does not parse: {exc}"
    func = first_public_function(tree)
    if func is None:
        return False, f"{mpath.name} has no public function to mutate"
    mutant = mutated_source(source, func)

    test_path = Path(test_file)
    if not test_path.is_absolute():
        test_path = worktree / test_path
    scratch = worktree / SCRATCH_DIR
    try:
        scratch_test = _write_scratch(scratch, mpath, module_dotted(mpath),
                                      mutant, test_path)
        rc, out = run_tests(worktree, scratch_test)
    except Exception as exc:                                        # noqa: BLE001
        return False, f"mutation run raised: {exc}"
    finally:
        shutil.rmtree(scratch, ignore_errors=True)

    if rc == 0:
        return (False, f"mutant survived: tests still pass with "
                       f"{func.name} stubbed")
    hit = _FAILED_RE.search(out or "")
    if hit:
        return (True, f"mutant killed: stubbing {func.name} -> "
                      f"{hit.group(1)} failed test(s)")
    return False, f"mutation run produced no test failure (rc={rc})"
