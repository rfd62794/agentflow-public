"""Repo scans behind the AgentFlow dependency list (see agentflow_loop.deplist).

Each scan returns what the repo uses -> the files that use it. Stdlib only.
"""
from __future__ import annotations

import ast
import ipaddress
import json
import re
import sys
import tomllib
import warnings
from pathlib import Path

# Wrapper names whose first positional argument, when a literal list, is an argv.
_ARGV_CALLS = {"run", "Popen", "check_output", "check_call", "call",
               "create_subprocess_exec", "run_cmd", "_run"}
_SCAN_DIRS = ("packages", "infra", "scripts", "tools")
_SKIP_PARTS = {"node_modules", "__pycache__", ".venv", ".terraform", ".worktrees"}
_URL = re.compile(r"https?://([A-Za-z0-9.-]+)")
_GCP_API = re.compile(r'"([a-z0-9-]+\.googleapis\.com)"')
_REQ_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
# name:tag where the name starts with a letter and has no dots; a registry prefix may have
# dots. Only read in image positions (see _image_slots).
_IMAGE = re.compile(r"^((?:[a-z0-9.-]+/)*[a-z][a-z0-9_-]*):([0-9][A-Za-z0-9._-]*)$")
_GO_ARGV = re.compile(r'(?:\[\]string\{|\bfind\(|\bargv0\()"([a-z][a-z0-9_.-]*)"\s*[,})]')
_PS_PROBE = re.compile(r"Get-Command\s+([A-Za-z][A-Za-z0-9_.-]*)", re.IGNORECASE)


def canon(name: str) -> str:
    """PEP 503 normalized distribution name."""
    return re.sub(r"[-_.]+", "-", name).lower()


def command_name(argv0: str) -> str:
    base = re.split(r"[\\/]", argv0.strip())[-1].lower()
    return re.sub(r"\.(exe|cmd|bat|ps1)$", "", base)


def _read(path: Path) -> str:
    """Text of a repo file; a UTF-8 byte-order mark (Windows PowerShell 5.1 writes one) is dropped."""
    return path.read_text(encoding="utf-8-sig")


def _rel_parts(path: Path, root: Path) -> tuple[str, ...]:
    """Path parts inside the repo, so a checkout under `.worktrees/` is not skipped."""
    return path.relative_to(root).parts


def _skipped(path: Path, root: Path) -> bool:
    parts = _rel_parts(path, root)
    return bool(_SKIP_PARTS.intersection(parts)) or any(s.startswith(".") for s in parts)


# ---------------------------------------------------------------------- repo scans

def _py_files(root: Path):
    paths = [root / "conftest.py"] if (root / "conftest.py").exists() else []
    for d in _SCAN_DIRS:
        if (root / d).is_dir():
            paths.extend(sorted((root / d).rglob("*.py")))
    for p in paths:
        if not _skipped(p, root):
            yield p, p.relative_to(root).as_posix()


def _is_test(rel: str) -> bool:
    name = rel.rsplit("/", 1)[-1]
    return "/tests_" in rel or "/tests/" in rel or name.startswith("test_") or name == "conftest.py"


_UNPARSED: set[str] = set()
# One check's code_scan result, shared by its four code scans; None outside a check,
# so a lone call never sees a stale tree.
_SHARED: dict[str, dict[str, dict[str, set[str]]]] | None = None


def reset_cache(share: bool = False) -> None:
    """Forget what the last check saw; `check()` calls this before (share=True) and after each run."""
    global _SHARED
    _UNPARSED.clear()
    _SIBLING.clear()
    _SHARED = {} if share else None


def _parse(path: Path):
    """AST of a file, or None and the file is reported.

    Trees are not kept: holding every tree in the repo costs close to 1 GB, and a test
    worker would keep that memory for the rest of the run."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            return ast.parse(_read(path))
    except (SyntaxError, UnicodeDecodeError, ValueError):
        _UNPARSED.add(path.as_posix())
        return None


def _walk(tree: ast.AST) -> list[ast.AST]:
    """Every node of a tree."""
    return list(ast.walk(tree))


def _docstring_ids(nodes) -> set[int]:
    """ids of docstring constants: links cited in docs are not dependencies."""
    out = set()
    for node in nodes:
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                out.add(id(body[0].value))
    return out


def workspace_names(root: Path) -> set[str]:
    names = set()
    for pp in (root / "packages").glob("*/pyproject.toml"):
        name = tomllib.loads(_read(pp)).get("project", {}).get("name")
        if name:
            names.add(canon(name))
    return names


def python_requirements(root: Path) -> dict[str, set[str]]:
    """Every third-party Python requirement the repo declares -> where it is declared."""
    found: dict[str, set[str]] = {}
    local = workspace_names(root)

    def add(req: str, where: str):
        m = _REQ_NAME.match(req)
        if m and canon(m.group(1)) not in local:
            found.setdefault(canon(m.group(1)), set()).add(where)

    roots = [root / "pyproject.toml"] if (root / "pyproject.toml").exists() else []
    for pp in [*roots, *sorted((root / "packages").glob("*/pyproject.toml"))]:
        where = pp.relative_to(root).as_posix()
        data = tomllib.loads(_read(pp))
        proj = data.get("project", {})
        reqs = list(proj.get("dependencies", []))
        for extra in proj.get("optional-dependencies", {}).values():
            reqs += extra
        for group in data.get("dependency-groups", {}).values():
            reqs += [r for r in group if isinstance(r, str)]
        reqs += data.get("build-system", {}).get("requires", [])
        for r in reqs:
            add(r, where)
    for rf in sorted((root / "infra").rglob("requirements*.txt")) if (root / "infra").is_dir() else []:
        if _skipped(rf, root):
            continue
        for line in _read(rf).splitlines():
            if line.strip() and not line.lstrip().startswith(("#", "-")):
                add(line, rf.relative_to(root).as_posix())
    return found


def _workspace_modules(root: Path) -> set[str]:
    """Top-level modules the workspace members expose (their packages and test dirs)."""
    names = {"conftest"}
    for member in (root / "packages").glob("*/"):
        for child in member.iterdir():
            if child.is_dir() and ((child / "__init__.py").exists() or child.name.startswith("tests_")):
                names.add(child.name)
    return names


def _is_sibling(path: Path, root: Path, top: str) -> bool:
    """`import top` resolves to a module next to the importing file (or a parent dir of it)."""
    key = (path.parent, top)
    if key not in _SIBLING:
        _SIBLING[key] = _sibling_lookup(path.parent, root, top)
    return _SIBLING[key]


_SIBLING: dict[tuple[Path, str], bool] = {}


def _sibling_lookup(d: Path, root: Path, top: str) -> bool:
    while True:
        if (d / f"{top}.py").exists() or (d / top / "__init__.py").exists():
            return True
        if d == root or root not in d.parents:
            return False
        d = d.parent


def code_scan(root: Path) -> dict[str, dict[str, set[str]]]:
    """One parse and one walk per Python file, feeding every per-file scan at once.

    The four code scans (imports, pytest plugins, commands, hosts) used to parse and
    walk every file separately - four parses and five walks per file, about two thirds
    of the dependency check's run time. Trees are still not kept past their file.
    Inside one `check()` the result is computed once and shared, so callers must
    not change it; the four public scans hand out copies."""
    key = str(root)
    if _SHARED is not None and key in _SHARED:
        return _SHARED[key]
    std = set(sys.stdlib_module_names)
    local = _workspace_modules(root)
    out: dict[str, dict[str, set[str]]] = {
        "python_imports": {}, "pytest_plugins": {}, "commands": {}, "hosts": {}}
    for path, rel in _py_files(root):
        tree = _parse(path)
        if tree is None:
            continue
        nodes = _walk(tree)
        test = _is_test(rel)
        _imports_in(nodes, path, rel, root, std, local, out["python_imports"])
        _plugins_in(nodes, path, rel, root, local, out["pytest_plugins"])
        _commands_in(nodes, rel, test, out["commands"])
        if not test:
            _hosts_in(nodes, rel, out["hosts"])
    if _SHARED is not None:
        _SHARED[key] = out
    return out


def python_imports(root: Path) -> dict[str, set[str]]:
    """Third-party top-level modules imported anywhere in the scanned trees."""
    return {k: set(v) for k, v in code_scan(root)["python_imports"].items()}


def _imports_in(nodes, path, rel, root, std, local, found) -> None:
    for node in nodes:
        if isinstance(node, ast.Import):
            mods = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            mods = [node.module]
        else:
            continue
        for mod in mods:
            top = mod.split(".")[0]
            if top in std or top in local or top.startswith("_") or _is_sibling(path, root, top):
                continue
            found.setdefault(top, set()).add(rel)


def pytest_plugins(root: Path) -> dict[str, set[str]]:
    """Plugins the test setup loads by name: `-p X` in addopts and `pytest_plugins = [...]`."""
    found: dict[str, set[str]] = {}
    pp = root / "pyproject.toml"
    if pp.exists():
        opts = tomllib.loads(_read(pp)).get("tool", {}).get("pytest", {}).get("ini_options", {})
        addopts = opts.get("addopts", "")
        addopts = " ".join(addopts) if isinstance(addopts, list) else addopts
        for name in re.findall(r"(?:^|\s)-p\s+([^\s'\"]+)", addopts):
            if not name.startswith("no:"):
                found.setdefault(name, set()).add("pyproject.toml [tool.pytest.ini_options] addopts")
    for name, where in code_scan(root)["pytest_plugins"].items():
        found.setdefault(name, set()).update(where)
    return found


def _plugins_in(nodes, path, rel, root, workspace, found) -> None:
    for node in nodes:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "pytest_plugins" for t in node.targets):
            vals = node.value.elts if isinstance(node.value, (ast.List, ast.Tuple)) else [node.value]
            for v in vals:
                if isinstance(v, ast.Constant) and isinstance(v.value, str):
                    top = v.value.split(".")[0]
                    if top not in workspace and not _is_sibling(path, root, top):
                        found.setdefault(v.value, set()).add(rel)


def locked_packages(root: Path) -> set[str]:
    """Every package uv.lock resolves (transitives included)."""
    lock = root / "uv.lock"
    return {canon(n) for n in re.findall(r'(?m)^name = "([^"]+)"', _read(lock))} if lock.exists() else set()


def images(root: Path) -> dict[str, set[str]]:
    """Container images (name:tag) named in infra Python, e.g. Cloud Build step images."""
    found: dict[str, set[str]] = {}
    for path, rel in _py_files(root):
        if not rel.startswith("infra/") or _is_test(rel):
            continue
        tree = _parse(path)
        if tree is None:
            continue
        for value in (leaf for slot in _image_slots(tree) for leaf in _leaves(slot)):
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                m = _IMAGE.match(value.value)
                if m and not _ignorable_host(m.group(1).split("/")[0]):
                    found.setdefault(value.value, set()).add(rel)
    return found


def _leaves(value: ast.AST):
    """A slot's own constants: through tuples, lists, sets, dict values and `a if c else b`."""
    if isinstance(value, (ast.Tuple, ast.List, ast.Set)):
        for elt in value.elts:
            yield from _leaves(elt)
    elif isinstance(value, ast.Dict):
        for v in value.values:
            yield from _leaves(v)
    elif isinstance(value, ast.IfExp):
        yield from _leaves(value.body)
        yield from _leaves(value.orelse)
    else:
        yield value


def _image_slots(tree: ast.AST):
    """Values in an image position: `image=...`, `{"image"/"name": ...}` (Cloud Build
    steps), `image = ...` / `*_image = ...`, and the default of an `--image` argument.
    A bare "host:22" elsewhere is not read as an image."""
    for node in _walk(tree):
        if isinstance(node, ast.keyword) and node.arg and "image" in node.arg.lower():
            yield node.value
        elif isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values):
                if isinstance(k, ast.Constant) and k.value in ("image", "name"):
                    yield v
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names = (getattr(t, "id", None) or getattr(t, "attr", "") for t in targets)
            if node.value is not None and any("image" in n.lower() for n in names):
                yield node.value
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            a = node.args
            pairs = list(zip(a.posonlyargs + a.args, [None] * (len(a.posonlyargs + a.args) - len(a.defaults)) + a.defaults))
            pairs += list(zip(a.kwonlyargs, a.kw_defaults))
            yield from (d for arg, d in pairs if d is not None and "image" in arg.arg.lower())
        elif (isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "add_argument"
              and node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value == "--image"):
            yield from (k.value for k in node.keywords if k.arg == "default")


def node_packages(root: Path) -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for pj in sorted((root / "packages").glob("*/package.json")):
        data = json.loads(_read(pj))
        for section in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
            for name in data.get(section, {}):
                found.setdefault(name, set()).add(pj.relative_to(root).as_posix())
    return found


def terraform_providers(root: Path) -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    if not (root / "infra").is_dir():
        return found
    for tf in _tf_files(root):
        for block in _blocks(_read(tf), "required_providers"):
            for src in re.findall(r'source\s*=\s*"([^"]+)"', block):
                found.setdefault(src.lower(), set()).add(tf.relative_to(root).as_posix())
    return found


def _tf_files(root: Path) -> list[Path]:
    if not (root / "infra").is_dir():
        return []
    return [tf for tf in sorted((root / "infra").rglob("*.tf")) if not _skipped(tf, root)]


def _blocks(text: str, keyword: str) -> list[str]:
    """Bodies of every `keyword { ... }` block (brace-matched)."""
    out = []
    for m in re.finditer(rf"\b{keyword}\s*\{{", text):
        depth, i = 1, m.end()
        while i < len(text) and depth:
            depth += {"{": 1, "}": -1}.get(text[i], 0)
            i += 1
        out.append(text[m.end():i - 1])
    return out


def commands(root: Path) -> dict[str, set[str]]:
    """Executables the code runs: literal argv[0] of subprocess calls and shutil.which names.

    Non-test code: any call named like a subprocess runner (`run`, `Popen`, `_run`, ...).
    Tests: only `subprocess.*`/`asyncio.*` calls, since tests build fake argvs freely.
    """
    found = {k: set(v) for k, v in code_scan(root)["commands"].items()}
    for go in sorted((root / "tools").rglob("*.go")) if (root / "tools").is_dir() else []:
        if not go.name.endswith("_test.go") and not _skipped(go, root):
            for name in _GO_ARGV.findall(_read(go)):
                found.setdefault(command_name(name), set()).add(go.relative_to(root).as_posix())
    for d in ("install", "scripts", "tools"):
        for ps in sorted((root / d).rglob("*.ps1")) if (root / d).is_dir() else []:
            if not _skipped(ps, root):
                for name in _PS_PROBE.findall(_read(ps)):
                    found.setdefault(command_name(name), set()).add(ps.relative_to(root).as_posix())
    return found


def _commands_in(nodes, rel, test, found) -> None:
    for node in nodes:
        if not isinstance(node, ast.Call) or not node.args:
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
        owner = func.value.id if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) else None
        first = node.args[0]
        if name == "which" and (owner == "shutil" or (owner is None and not test)):
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                found.setdefault(command_name(first.value), set()).add(rel)
            continue
        if name not in _ARGV_CALLS or (test and owner not in ("subprocess", "asyncio")):
            continue
        if isinstance(first, (ast.List, ast.Tuple)) and first.elts:
            head = first.elts[0]
            if isinstance(head, ast.Constant) and isinstance(head.value, str) and head.value:
                found.setdefault(command_name(head.value), set()).add(rel)
    if not test:
        # An argv built away from the call site, e.g. `return ["rsync", "--archive", ...]`:
        # a list literal whose first item is a bare word and whose second is a flag.
        for node in nodes:
            if isinstance(node, ast.List) and len(node.elts) >= 2:
                head, flag = node.elts[0], node.elts[1]
                if (isinstance(head, ast.Constant) and isinstance(head.value, str)
                        and isinstance(flag, ast.Constant) and isinstance(flag.value, str)
                        and re.fullmatch(r"[A-Za-z][\w.:\\/-]*", head.value)
                        and flag.value.startswith("-")):
                    found.setdefault(command_name(head.value), set()).add(rel)


def _ignorable_host(host: str) -> bool:
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def hosts(root: Path) -> dict[str, set[str]]:
    """Network hosts in string literals of non-test code, plus GCP APIs enabled in infra."""
    found = {k: set(v) for k, v in code_scan(root)["hosts"].items()}
    for tf in _tf_files(root):
        for api in _GCP_API.findall(_read(tf)):
            found.setdefault(api, set()).add(tf.relative_to(root).as_posix())
    return found


def _hosts_in(nodes, rel, found) -> None:
    docs = _docstring_ids(nodes)
    for node in nodes:
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs:
            for host in _URL.findall(node.value):
                host = host.lower().rstrip(".")
                if not _ignorable_host(host):
                    found.setdefault(host, set()).add(rel)
