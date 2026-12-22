"""OpenCode lane post-run gate (WP2): re-verify the worktree after the model ran.

The permission deny rules are guardrails, not a sandbox, so nothing the child
reports is trusted. Every function here is pure over text (or takes injected
callables) and returns `None` on pass or a named REJECT reason.
"""

from __future__ import annotations

import ast
import re

from agentflow_loop import pilot_test_gate
from agentflow_loop.opencode_lane_plan import impurity, is_protected
from agentflow_loop.opencode_lane_scan import extra_scan
from agentflow_loop.opencode_lane_tmp import LOCAL_TOPS

LEFTOVERS = ("opencode.json", ".opencode")
SHORT_S = 5
NET_IMPORTS = ("subprocess", "socket", "requests", "urllib", "http", "ctypes", "winreg")
_USER_PATH = re.compile(r"[A-Za-z]:[\\/]+Users[\\/]|/Users/|/home/[A-Za-z]|~[\\/]")
_URL = re.compile(r"\b(?:https?|ftp|wss?)://", re.I)


def _norm(path: str) -> str:
    return path.replace("\\", "/").strip().strip('"')


def parse_porcelain(out: str) -> list[tuple[str, str]]:
    """`git status --porcelain` -> [(XY, path)] (rename target kept)."""
    rows = []
    for line in (out or "").splitlines():
        if len(line) >= 4:
            rows.append((line[:2], _norm(line[3:].rsplit(" -> ", 1)[-1])))
    return rows


def scope_check(porcelain: str, expected_test: str | None = None) -> tuple[str | None, str | None]:
    """(new_test_file, reject_reason). Exactly one new untracked tests* .py file may exist.

    A leftover `opencode.json` or `.opencode` is a REJECT (the launcher unlinks its
    transient config before returning, so any trace afterwards is a leftover);
    a changed conftest/fixture/__init__/existing file is a REJECT."""
    new = []
    for xy, path in parse_porcelain(porcelain):
        parts = path.rstrip("/").split("/")
        if parts[0] in LEFTOVERS or parts[-1] in LEFTOVERS:
            return None, f"leftover {parts[-1] if parts[-1] in LEFTOVERS else parts[0]}"
        if xy != "??":
            return None, f"diff changes existing file {path}"
        if path.endswith("/"):
            return None, f"untracked directory {path} (only one new file allowed)"
        base = parts[-1]
        if base in ("conftest.py", "__init__.py") or "fixtures" in parts[:-1]:
            return None, f"new {base} (conftest/fixture/__init__ changes rejected)"
        new.append(path)
    if not new:
        return None, "no new test file added"
    if len(new) > 1:
        return None, f"{len(new)} new files (exactly one allowed)"
    only = new[0]
    if not pilot_test_gate.is_test_path(only):
        return None, f"new file {only} is not a .py file under a tests* directory"
    if expected_test and _norm(expected_test) != only:
        return None, f"new file {only} is not the requested {_norm(expected_test)}"
    if is_protected(only):
        return None, f"new file {only} is in a protected path"
    return only, None


def _imports(tree) -> list[str]:
    names = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.append(node.module)
    return names


def _write_mode(call) -> bool:
    index = 0 if isinstance(call.func, ast.Attribute) else 1   # Path.open(mode) vs open(f, mode)
    mode = call.args[index] if len(call.args) > index else None
    for kw in call.keywords:
        if kw.arg == "mode":
            mode = kw.value
    if isinstance(mode, ast.Constant) and isinstance(mode.value, str):
        return any(c in mode.value for c in "wax+")
    return mode is not None


def security_scan(text: str, scrub_fn) -> str | None:
    """REJECT reason for a secret/user path (scrub changes the text), an absolute user
    path, a URL, os.system/subprocess/socket, or open() in a write mode."""
    if scrub_fn(text) != text:
        return "scrub patterns matched (secret or user path in the file)"
    if _USER_PATH.search(text):
        return "absolute user path in the file"
    if _URL.search(text):
        return "URL in the file"
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return "test file does not parse"
    for name in _imports(tree):
        if name.split(".")[0] in NET_IMPORTS:
            return f"imports {name}"
        top = name.split(".")[0]
        if top.startswith(LOCAL_TOPS) and is_protected(name.replace(".", "/")):
            return f"imports protected module {name}"
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name) \
                and fn.value.id == "os" and fn.attr in ("system", "popen", "startfile"):
            return f"calls os.{fn.attr}"
        if (isinstance(fn, ast.Name) and fn.id == "open" or
                isinstance(fn, ast.Attribute) and fn.attr == "open") and _write_mode(node):
            return "open() in a write mode"
    # The planner's hardened impurity gate (#1349), file io left to tmp_path, then the extras.
    return impurity(text, allow_file_io=True) or extra_scan(tree)


def _num_const(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) \
            and not isinstance(node.value, bool):
        return node.value
    return None


_BUILTINS = frozenset({"str", "int", "float", "bool", "len", "list", "set", "dict", "tuple",
                       "sorted", "repr", "bytes", "frozenset", "sum", "min", "max", "abs"})


def _src_call(node, called):
    """The Call an expression is, or the Call a plain name was assigned from."""
    if isinstance(node, ast.Call):
        return node
    return called.get(node.id) if isinstance(node, ast.Name) else None


def _is_builtin(func) -> bool:
    return isinstance(func, ast.Name) and func.id in _BUILTINS


def tautology_reason(text: str) -> str | None:
    """Heuristic REJECT reason: no assertions, a trivially true assertion, an expected
    side computed by the same call as the actual side, a sleep, or a short deadline."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return "test file does not parse"
    asserts = [n for n in ast.walk(tree) if isinstance(n, ast.Assert)]
    raises = any(isinstance(n, ast.Call) and "raises" in ast.dump(n.func) for n in ast.walk(tree))
    if not asserts and not raises:
        return "no assertions"
    called = {}                       # name -> the Call it was assigned from
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)                 and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            called[node.targets[0].id] = node.value
    for node in asserts:
        test = node.test
        if isinstance(test, ast.Constant) and test.value:
            return "constant-true assertion"
        if isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], ast.Eq):
            left, right = test.left, test.comparators[0]
            if ast.dump(left) == ast.dump(right):
                return "assertion compares an expression with itself"
            lc, rc = _src_call(left, called), _src_call(right, called)
            if lc is not None and rc is not None and ast.dump(lc.func) == ast.dump(rc.func)                     and not _is_builtin(lc.func):
                return "expected value is computed by the function under test"
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            f = node.func
            if (isinstance(f, ast.Attribute) and f.attr == "sleep") or \
                    (isinstance(f, ast.Name) and f.id == "sleep"):
                return "calls sleep"
            for kw in node.keywords:
                value = _num_const(kw.value)
                if kw.arg and re.search(r"timeout|deadline", kw.arg, re.I) \
                        and value is not None and 0 < value < SHORT_S:
                    return f"short {kw.arg} literal ({value}s)"
        if isinstance(node, ast.Assign):
            value = _num_const(node.value)
            for t in node.targets:
                if isinstance(t, ast.Name) and re.search(r"timeout|deadline", t.id, re.I) \
                        and value is not None and 0 < value < SHORT_S:
                    return f"short {t.id} literal ({value}s)"
    return None


def order_swap(pytest, test_file: str) -> str | None:
    """Run the file, then the same tests in reversed collection order. `pytest(args)`
    is the injected runner returning (rc, output). Both runs must pass."""
    rc, out = pytest([test_file])
    if rc != 0:
        return f"new tests fail against worktree code (rc={rc})"
    rc, out = pytest(["--collect-only", "-q", test_file])
    ids = [ln.strip() for ln in out.splitlines() if "::" in ln]
    if rc != 0 or not ids:
        return "could not collect tests for the order-swap run"
    rc, out = pytest(list(reversed(ids)))
    if rc != 0:
        return f"tests fail in reversed order (state leak, rc={rc})"
    return None
