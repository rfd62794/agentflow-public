"""`affected_tests`: the push-time selector - which tests a diff can reach.

The 2026-11-29 core rule (docs/NARROW_TESTING.md): a push runs only the
tests its change can reach; the full suite still gates every merge. This
module maps a changed-file list to pytest targets through the repo's own
import graph (ast-parsed, nothing imported or run):

- a changed source module seeds a reverse-import walk; every `test_*.py`
  the walk reaches is selected. Importing a package runs its `__init__`, so
  a changed `__init__.py` seeds every module under that package too;
- a dotted string naming a module (`monkeypatch.setattr("pkg.mod.attr")`,
  `importlib.import_module("pkg.mod")`) counts as an import edge;
- a changed test file selects itself; a changed test helper selects the
  tests that import it, else its whole tests dir;
- a non-.py file inside a tests dir (fixture data) selects that tests dir;
- a walk that reaches a tests dir's conftest.py selects that whole dir
  (a conftest runs for every test under it);
- the tree-scanning guard tests (_GUARDS) are appended to every narrowed
  selection: they read the code/docs tree rather than import the change,
  so the walk can never reach them (they went red on main unseen, 2026-12).

A conftest is reached through what loading it executes: module-level
imports, plus every import inside a fixture-side module (conftest, tests-dir
helper, `testing*.py`) because its fixtures run for each test under it. An
import inside an ordinary function body is an edge for the test-file walk
only - a test that calls that function imports its module.

Every doubt widens, never narrows - the result is FULL when: the diff
touches test or dependency config (pyproject.toml, uv.lock, pytest.ini,
any conftest.py ...), a repo-root or non-package file, a non-.py file
outside a tests dir, the verify / merge / queue-write machinery
(verify_tier's held + machinery paths) or this selector itself; the walk
reaches the repo-root conftest.py (it runs for every test); a changed
module reaches no test; or the file list is empty or unreadable. A diff of provably inert docs (verify_tier's
zero-behavior shapes) has NOTHING to run.

The exit contract is NARROW_TESTING's one-contract-per-repo rule: 0 = a
selective set (one pytest target per stdout line), 10 = run the full suite,
20 = nothing to run, anything else = full.

    python -m agentflow_loop.affected_tests --base origin/main [--head HEAD]
    python -m agentflow_loop.affected_tests --files-from <file-list>
"""

from __future__ import annotations

import argparse
import ast
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

SELECTIVE, FULL, NOTHING = 0, 10, 20
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

#: Test / dependency configuration: a change here can move every test.
_CONFIG_NAMES = ("conftest.py", "pyproject.toml", "uv.lock", "pytest.ini",
                 "setup.cfg", "tox.ini", ".python-version", "requirements.txt")
#: The selection machinery itself (verify_tier covers the verify side).
_SELF = ("affected_tests.py", "testing_shard.py", "shard_drive.py")
#: The repo-root conftest's graph name (it is no importable module).
ROOT_CONFTEST = "<root>.conftest"
#: Guard tests that scan the tree instead of importing the change - appended
#: to every SELECTIVE result so a narrowed push still runs them.
_GUARDS = (
    "packages/core/tests_core/test_architecture.py",
    "packages/loop/tests_loop/test_ledgers.py",
    "packages/loop/tests_loop/test_no_popups.py",
    "packages/queue/tests_queue/test_sandbox.py",
)


@dataclass
class Selection:
    code: int
    targets: list = field(default_factory=list)
    why: str = ""


@dataclass
class _Graph:
    modules: dict          # dotted name -> repo-relative path
    importers: dict        # dotted name -> set of dotted names importing it
    eager: dict = field(default_factory=dict)   # the module-level subset


def _module_name(rel: str) -> list[str]:
    """The dotted names a repo-relative `packages/<pkg>/...py` path imports
    as: `<top>.a.b` for source and tests dirs alike (tests dirs also by bare
    stem, the rootdir-insertion form `import fake_cli` resolves). [] for a
    path outside packages/."""
    if rel == "conftest.py":
        return [ROOT_CONFTEST]
    parts = rel.split("/")
    if len(parts) < 3 or parts[0] != "packages" or not rel.endswith(".py"):
        return []
    mod = parts[2:]
    mod[-1] = mod[-1][:-3]
    if mod[-1] == "__init__":
        mod = mod[:-1]
    if not mod:
        return []
    names = [".".join(mod)]
    if _in_tests_dir(rel) and len(mod) > 1 and mod[-1] != "conftest":
        names.append(mod[-1])
    return names


def _in_tests_dir(rel: str) -> bool:
    parts = rel.split("/")
    return len(parts) > 3 and parts[0] == "packages" and (
        parts[2] == "tests" or parts[2].startswith("tests_"))


def _tests_dir(rel: str) -> str:
    return "/".join(rel.split("/")[:3])


def _is_test_file(rel: str) -> bool:
    name = rel.rsplit("/", 1)[-1]
    return _in_tests_dir(rel) and name.startswith("test_") and name.endswith(".py")


def _resolve(name: str, modules: dict) -> str | None:
    """The longest known module `name` is, or is an attribute path under."""
    while name:
        if name in modules:
            return name
        if "." not in name:
            return None
        name = name.rsplit(".", 1)[0]
    return None


def _lazy_nodes(tree: ast.AST) -> set:
    """ids of nodes inside a def/lambda body - run only when it is called."""
    lazy = set()
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            lazy |= {id(n) for n in ast.walk(fn) if n is not fn}
    return lazy


def _edges(tree: ast.AST, own: str, is_pkg: bool, modules: dict) -> tuple[set, set]:
    """(all, module-level) known modules one file imports. Statements and
    dotted strings both count; a dotted string is never module-level."""
    out, eager = set(), set()
    lazy = _lazy_nodes(tree)
    pkg = own if is_pkg else own.rpartition(".")[0]
    for node in ast.walk(tree):
        before = set(out)
        if isinstance(node, ast.Import):
            for a in node.names:
                if (m := _resolve(a.name, modules)):
                    out.add(m)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                anchor = pkg.split(".") if pkg else []
                anchor = anchor[:len(anchor) - (node.level - 1)] if node.level > 1 else anchor
                base = ".".join([*anchor, *([base] if base else [])])
            for a in node.names:
                full = f"{base}.{a.name}" if base else a.name
                if full in modules:
                    out.add(full)
                elif (m := _resolve(base, modules)):
                    out.add(m)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) \
                and "." in node.value and " " not in node.value \
                and len(node.value) < 200:
            if (m := _resolve(node.value, modules)) and "." in m:
                out.add(m)
            continue
        if id(node) not in lazy:
            eager |= out - before
    out.discard(own)
    eager.discard(own)
    return out, eager & out


def build_graph(root) -> _Graph:
    """The repo's module index and reverse import graph over packages/**.py."""
    root = Path(root)
    paths = {}
    found = sorted((root / "packages").glob("*/**/*.py"))
    if (root / "conftest.py").is_file():
        found.append(root / "conftest.py")
    for p in found:
        rel = p.relative_to(root).as_posix()
        if "/node_modules/" in rel or "/.venv/" in rel:
            continue
        for name in _module_name(rel):
            paths.setdefault(name, rel)
    importers: dict = {}
    eager_importers: dict = {}
    for name, rel in paths.items():
        if name != _module_name(rel)[0]:
            continue                      # parse each file once, by its dotted name
        try:
            tree = ast.parse((root / rel).read_text(encoding="utf-8"))
        except (OSError, SyntaxError, ValueError):
            continue
        every, eager = _edges(tree, name, rel.endswith("__init__.py"), paths)
        for dep in every:
            importers.setdefault(dep, set()).add(name)
        for dep in eager:
            eager_importers.setdefault(dep, set()).add(name)
    return _Graph(paths, importers, eager_importers)


def _fixture_side(rel: str) -> bool:
    """A module whose function bodies run for every test that loads it: a
    conftest, a tests-dir helper, or a shared `testing*.py` fixture module."""
    name = rel.rsplit("/", 1)[-1]
    return name == "conftest.py" or _in_tests_dir(rel) or name.startswith("testing")


def _reach(graph: _Graph, seeds: set, loaded: bool = False) -> set:
    """Every module that imports one of `seeds`, transitively. `loaded`
    follows only the edges a module's mere loading executes: module-level
    imports, plus any import inside a fixture-side module (its fixtures and
    hooks run for every test under it) - the set a conftest drags in."""
    seen, todo = set(seeds), list(seeds)
    while todo:
        cur = todo.pop()
        for imp in graph.importers.get(cur, ()):
            if imp in seen:
                continue
            if loaded and imp not in graph.eager.get(cur, ()) \
                    and not _fixture_side(graph.modules.get(imp, "")):
                continue
            seen.add(imp)
            todo.append(imp)
    return seen


def _full_path(rel: str) -> str:
    """The reason a path forces FULL on its own, or ""."""
    from agentflow_loop import verify_tier
    name = rel.rsplit("/", 1)[-1]
    if name in _CONFIG_NAMES or name.startswith("requirements"):
        return f"test/dependency config {rel}"
    if name in _SELF:
        return f"the test-selection machinery {rel}"
    if verify_tier._held(rel) or verify_tier._machinery(rel):
        return f"verify/merge machinery {rel}"
    if not rel.startswith("packages/") or rel.startswith("packages/vscode/"):
        return f"{rel} is outside the mapped packages/"
    if not rel.endswith(".py") and not _in_tests_dir(rel):
        return f"{rel} is non-Python package data a test may read"
    return ""


def select(files, root) -> Selection:
    """The pytest targets `files` (repo-relative, `git diff --name-only`
    form) can reach in the checkout at `root`. Fail-closed: see module doc."""
    from agentflow_loop import verify_tier
    files = sorted({str(f).strip().replace("\\", "/") for f in files or []
                    if str(f).strip()})
    if not files:
        return Selection(FULL, why="no file list: nothing proves the change is small")
    live = [f for f in files if not verify_tier._zero_behavior(f)]
    if not live:
        return Selection(NOTHING, why=f"{len(files)} inert docs file(s): no test can reach them")
    for f in live:
        if (why := _full_path(f)):
            return Selection(FULL, why=why)
    graph = build_graph(root)
    targets, seeds = set(), {}
    missing_tests = []
    for f in live:
        if not f.endswith(".py"):
            targets.add(_tests_dir(f))                # fixture data in a tests dir
        elif _is_test_file(f):
            if (Path(root) / f).exists():
                targets.add(f)
            else:
                missing_tests.append(f)
        else:
            names = _module_name(f)
            seeds[f] = {names[0]} | {m for m in graph.modules
                                     if f.endswith("__init__.py")
                                     and m.startswith(names[0] + ".")}
    for f, seed in seeds.items():
        reached = _reach(graph, seed)
        tests = {graph.modules[m] for m in reached
                 if m in graph.modules and _is_test_file(graph.modules[m])}
        for m in _reach(graph, seed, loaded=True):
            rel = graph.modules.get(m, "")
            if rel.endswith("conftest.py"):
                if not _in_tests_dir(rel):
                    return Selection(FULL, why=f"{f} reaches {rel}")
                tests.add(rel.rsplit("/", 1)[0])  # a conftest runs for its whole dir
        if not tests:
            if _in_tests_dir(f):
                targets.add(_tests_dir(f))            # a helper loaded by path
                continue
            return Selection(FULL, why=f"{f} reaches no test: cannot be placed")
        targets |= tests
    if missing_tests:
        shown = ", ".join(missing_tests[:3])
        return Selection(FULL, why=f"deleted test file(s) cannot be placed: {shown}")
    dirs = {t for t in targets if not t.endswith(".py")}
    targets = {t for t in targets
               if t in dirs or not any(t.startswith(d + "/") for d in dirs)}
    if not targets:
        return Selection(FULL, why="only deleted test files: deletion cannot be placed")
    targets |= set(_GUARDS)
    return Selection(SELECTIVE, sorted(targets),
                     why=f"{len(live)} changed file(s) reach {len(targets)} target(s)")


def changed_files(root, base: str, head: str = "HEAD") -> list[str] | None:
    """`git diff --name-only --no-renames base...head`; None on any failure
    (an unknown base selects FULL, never a narrower set)."""
    try:
        out = subprocess.run(["git", "diff", "--name-only", "--no-renames",
                              f"{base}...{head}"], cwd=str(root),
                             capture_output=True, text=True, timeout=60,
                             creationflags=_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    return [ln for ln in out.stdout.splitlines() if ln.strip()]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="affected_tests", description=__doc__.split("\n\n")[0])
    ap.add_argument("--root", default=".", help="the checkout (default: cwd)")
    ap.add_argument("--base", help="diff base ref (merge-base form base...head)")
    ap.add_argument("--head", default="HEAD")
    ap.add_argument("--files-from", help="a file with one changed path per line")
    args = ap.parse_args(argv)
    root = Path(args.root).resolve()
    if args.files_from:
        try:
            files = Path(args.files_from).read_text(encoding="utf-8").splitlines()
        except OSError:
            files = None
    elif args.base:
        files = changed_files(root, args.base, args.head)
    else:
        files = None
    sel = select(files or [], root) if files is not None \
        else Selection(FULL, why="the changed-file list could not be read")
    for t in sel.targets:
        print(t)
    print(f"affected-tests: {('selective', 'full', 'nothing')[(0, 10, 20).index(sel.code)]}"
          f" - {sel.why}", file=sys.stderr)
    return sel.code


if __name__ == "__main__":
    sys.exit(main())
