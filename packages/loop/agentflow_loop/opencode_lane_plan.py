"""OpenCode lane planner (WP1): pick candidate modules for the OpenCode Go lane.

Pure: no git, no file reads, no clock. The caller gathers `rows` (one dict per
module) and passes the `[opencode.lane]` table as `cfg` (with `allowed_repos`
copied in from `[opencode]`), plus how many lane tasks already ran today. Row
keys: `repo`, `path` (repo-relative, posix), `source`, optional `lines`,
`tests` (names of test files that reference the module; a missing key means
unknown and fails closed), optional `test_path`.

A module is a candidate only when ALL hold (the first failing gate is the
reason, see `explain`): repo allowed, not protected, size within
[MIN_LINES, max_lines], parses, no impure import or call (network, process,
registry, ctypes, dynamic import or eval, aliased or from-imported forms; file writes unless `allow_file_io`), has a public function
or class, and no test references it. Defaults are strict; the caps only move
through cfg (`max_lines` is clamped to 300, `protected_globs` only ADDS to the
defaults). Ordering is deterministic: smallest first, then path.
"""

from __future__ import annotations

import ast
import fnmatch
import posixpath
from dataclasses import dataclass

DEFAULT_MAX_LINES = 250
HARD_MAX_LINES = 300
MIN_LINES = 20
DEFAULT_PER_PASS = 1
DEFAULT_PER_DAY = 4

# Modules (and dotted prefixes) whose import or use makes a module impure.
BANNED_MODULES = frozenset({
    "subprocess", "socket", "requests", "urllib", "http", "ctypes", "winreg", "httpx",
    "aiohttp", "ftplib", "smtplib", "multiprocessing", "importlib", "builtins", "pickle",
    "marshal", "shelve", "socketserver", "asyncio.subprocess", "telnetlib", "_winapi",
    "pty", "imp", "runpy", "code", "codeop", "xmlrpc", "poplib", "imaplib", "nntplib"})
FILE_IMPORTS = frozenset({"shutil", "tempfile"})
BANNED_BUILTIN_NAMES = frozenset({"eval", "exec", "compile", "__import__", "getattr",
                                  "__builtins__"})
OS_MODULES = frozenset({"os", "posix", "nt"})
OS_SPAWN = frozenset({"system", "popen", "startfile", "kill", "killpg", "fork", "forkpty",
                      "posix_spawn", "posix_spawnp", "putenv", "unsetenv"})
OS_SPAWN_PREFIXES = ("exec", "spawn")
OS_WRITE = frozenset({"remove", "rename", "renames", "replace", "makedirs", "mkdir",
                      "unlink", "rmdir", "removedirs", "chmod", "chown", "symlink", "link",
                      "truncate", "write", "fdopen"})
SHUTIL_ALWAYS = frozenset({"rmtree"})
STAR_RISKY = frozenset({"os", "posix", "nt", "shutil", "pathlib", "io", "tempfile"})
OPEN_NAMES = frozenset({"open", "io.open", "codecs.open", "_io.open"})
PATH_WRITE = frozenset({"write_text", "write_bytes", "touch", "mkdir", "unlink",
                        "rmdir", "rename", "replace", "symlink_to", "hardlink_to"})

PROTECTED_TOKENS = ("auth", "secret", "identity", "credential", "token",
                    "autopilot", "merge", "verify")
PROTECTED_GLOBS = (
    "packages/core/*", "packages/core/**",
    # the lane's own gates and the repo's safety files (a lane test must not target them)
    "**/heavy_gate.py", "**/scrub.py", "**/opencode_agent*.py", "**/opencode_lane_*.py",
    "**/pilot_test_gate.py", "**/pilot_test_mutation*.py", "**/*mutation_check*.py",
    "**/verify*.py", "**/merge*.py", "**/safe_merge*.py", "**/autopilot*.py",
    "**/identity*.py", "**/secrets*.py", "**/auth*.py", "**/queue_block*.py",
    "**/git_locks*.py", "**/power.py",
    "docs/identity/**", "docs/autopilot/**", ".github/**", "approvers/**",
    # D-01 (docs/decisions/standing-grants-and-decisions-register.md): the protected repos
    # ProtectedApp and ProtectedLists stay untouched (the path-shaped part).
    "**/ProtectedApp/**", "**/ProtectedLists/**",
)


@dataclass(frozen=True)
class Task:
    repo: str
    path: str
    slug: str
    lines: int
    test_path: str


def module_slug(path: str) -> str:
    """The path lowercased, separators and dots turned into `-` (the .py dropped)."""
    p = str(path).replace("\\", "/").lower()
    if p.endswith(".py"):
        p = p[:-3]
    return "".join(c if c.isalnum() else "-" for c in p).strip("-")


def derive_test_path(path: str) -> str:
    """packages/<pkg>/<mod>/x.py -> packages/<pkg>/tests_<pkg>/test_x.py, else tests/test_x.py."""
    parts = str(path).replace("\\", "/").split("/")
    stem = parts[-1][:-3] if parts[-1].endswith(".py") else parts[-1]
    if len(parts) >= 4 and parts[0] == "packages":
        return f"packages/{parts[1]}/tests_{parts[1]}/test_{stem}.py"
    return f"tests/test_{stem}.py"


def dotted_name(path: str) -> str:
    """packages/loop/agentflow_loop/foo.py -> agentflow_loop.foo (best effort)."""
    parts = str(path).replace("\\", "/").split("/")
    if parts and parts[0] == "packages" and len(parts) >= 3:
        parts = parts[2:]
    if parts and parts[-1].endswith(".py"):
        parts[-1] = parts[-1][:-3]
    return ".".join(p for p in parts if p)


def _int(value, default, lo, hi):
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return max(lo, min(hi, value))


def lane_limits(cfg) -> dict:
    """The planner options with wrong types folded back to the strict defaults."""
    cfg = cfg if isinstance(cfg, dict) else {}
    extra = cfg.get("protected_globs")
    extra = [g for g in extra if isinstance(g, str) and g] if isinstance(extra, list) else []
    repos = cfg.get("allowed_repos")
    repos = [r for r in repos if isinstance(r, str)] if isinstance(repos, list) else []
    return {
        "max_lines": _int(cfg.get("max_lines"), DEFAULT_MAX_LINES, MIN_LINES, HARD_MAX_LINES),
        "per_pass": _int(cfg.get("per_pass"), DEFAULT_PER_PASS, 0, 4),
        "per_day": _int(cfg.get("per_day"), DEFAULT_PER_DAY, 0, 50),
        "allow_file_io": cfg.get("allow_file_io") is True,
        "protected_globs": list(PROTECTED_GLOBS) + extra,
        "allowed_repos": repos,
    }


def _glob_hit(text: str, glob: str) -> bool:
    g = glob.replace("\\", "/").casefold()
    cands = [g] + ([g[3:]] if g.startswith("**/") else [])
    return any(fnmatch.fnmatchcase(text, c) for c in cands)


def _relative_candidates(path) -> list[str] | None:
    """Repo-relative, normalised, case-folded forms of `path`; None = cannot be trusted."""
    raw = str(path).replace("\\", "/")
    if not raw.strip() or any(ord(c) < 32 for c in raw):
        return None
    drive = len(raw) > 1 and raw[1] == ":" and raw[0].isalpha()
    rooted = drive or raw.startswith("/")
    if drive:
        raw = raw[2:]
    segs = [s for s in raw.split("/") if s not in ("", ".")]
    if not segs or ".." in segs:
        return None
    if not rooted:
        return [posixpath.normpath("/".join(segs)).casefold()]
    marks = [i for i, s in enumerate(segs) if s.casefold() == "packages"]
    if not marks:
        return None
    return ["/".join(segs[i:]).casefold() for i in marks] + ["/".join(segs).casefold()]


def is_protected(path: str, globs=PROTECTED_GLOBS) -> bool:
    """True for protected paths and for any path that cannot be made repo-relative."""
    cands = _relative_candidates(path)
    if cands is None:
        return True
    for p in cands:
        forms = [p] if "." in p.rsplit("/", 1)[-1] else [p, p + ".py"]
        if any(tok in p for tok in PROTECTED_TOKENS):
            return True
        if any(_glob_hit(f, g) for f in forms for g in list(globs) + list(PROTECTED_GLOBS)):
            return True
    return False


def _is_write_open(call: ast.Call) -> bool:
    mode = call.args[1] if len(call.args) > 1 else None
    for kw in call.keywords:
        if kw.arg == "mode":
            mode = kw.value
    if mode is None:
        return False
    if isinstance(mode, ast.Constant) and isinstance(mode.value, str):
        return any(c in mode.value for c in "wax+")
    return True  # a non-literal mode is unknown: treat as a write


def _banned_module(name: str) -> bool:
    return any(name == b or name.startswith(b + ".") for b in BANNED_MODULES)


def _aliases(tree) -> dict:
    """local name -> dotted origin, from Import, ImportFrom and simple `x = y` rebinding."""
    out: dict = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.asname:
                    out[a.asname] = a.name
                else:
                    out[a.name.split(".")[0]] = a.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            for a in node.names:
                if a.name != "*":
                    out[a.asname or a.name] = f"{node.module}.{a.name}"
    for _ in range(3):
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and len(node.targets) == 1 \
                    and isinstance(node.targets[0], ast.Name):
                full = _resolve(node.value, out)
                if full:
                    out[node.targets[0].id] = full
    return out


def _resolve(node, aliases: dict) -> str | None:
    if isinstance(node, ast.Name):
        return aliases.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        base = _resolve(node.value, aliases)
        return f"{base}.{node.attr}" if base else None
    return None


def _root(node) -> str | None:
    while isinstance(node, ast.Attribute):
        node = node.value
    return node.id if isinstance(node, ast.Name) else None


def _bad_name(full: str, allow_file_io: bool) -> str | None:
    """Why the dotted name `full` (already alias-resolved) is not allowed, or None."""
    parts = full.split(".")
    if _banned_module(full):
        return f"uses {full}"
    if parts[0] in FILE_IMPORTS and not allow_file_io:
        return f"uses {full} (file io)"
    if parts[0] == "shutil" and len(parts) > 1 and parts[1] in SHUTIL_ALWAYS:
        return f"calls {full}"
    if parts[0] in OS_MODULES and len(parts) > 1:
        member = parts[1]
        if member in OS_SPAWN or member.startswith(OS_SPAWN_PREFIXES):
            return f"calls os.{member}"
        if member in OS_WRITE and not allow_file_io:
            return f"calls os.{member}"
    return None


def _import_reason(node, allow_file_io: bool) -> str | None:
    if isinstance(node, ast.Import):
        for a in node.names:
            if _banned_module(a.name):
                return f"imports {a.name}"
            if _bad_name(a.name, allow_file_io):
                return f"imports {a.name} (file io)"
        return None
    if node.level != 0 or not node.module:
        return None
    if _banned_module(node.module):
        return f"imports {node.module}"
    top = node.module.split(".")[0]
    for a in node.names:
        if a.name == "*" and top in STAR_RISKY:
            return f"star import from {node.module}"
        if _bad_name(f"{node.module}.{a.name}", allow_file_io) \
                or _banned_module(f"{node.module}.{a.name}"):
            return f"imports {node.module}.{a.name}"
    if top in FILE_IMPORTS and not allow_file_io:
        return f"imports {node.module} (file io)"
    return None


def _call_reason(node: ast.Call, aliases: dict, allow_file_io: bool) -> str | None:
    fn = node.func
    full = _resolve(fn, aliases)
    if full in BANNED_BUILTIN_NAMES:
        return f"calls {full}"
    if allow_file_io:
        return None
    if full in OPEN_NAMES or (isinstance(fn, ast.Attribute) and fn.attr == "open"):
        if _is_write_open(node):
            return "open() in a write mode"
    if isinstance(fn, ast.Attribute) and fn.attr in PATH_WRITE \
            and (full or "").split(".")[0] not in OS_MODULES:
        return f"calls .{fn.attr}()"
    return None


def impurity(source: str, allow_file_io: bool = False) -> str | None:
    """The first reason the source is not pure enough for the lane, or None."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return "source does not parse"
    aliases = _aliases(tree)
    for node in ast.walk(tree):
        bad = None
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            bad = _import_reason(node, allow_file_io)
        elif isinstance(node, ast.Name) and node.id in BANNED_BUILTIN_NAMES:
            bad = f"calls {node.id}"
        elif isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load):
            full = _resolve(node, aliases)
            bad = _bad_name(full, allow_file_io) if full and _root(node) in aliases else None
        elif isinstance(node, ast.Call):
            bad = _call_reason(node, aliases, allow_file_io)
        if bad:
            return bad
    return None


def _has_public(source: str) -> bool:
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return False
    return any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
               and not n.name.startswith("_") for n in tree.body)


def _line_count(row: dict) -> int:
    declared = row.get("lines")
    declared = declared if isinstance(declared, int) and not isinstance(declared, bool) else 0
    return max(len(row["source"].splitlines()), declared)


def explain(row, limits: dict) -> str | None:
    """Why this row is not a candidate (a stable reason string), or None when it is."""
    if not isinstance(row, dict):
        return "malformed row"
    path = row.get("path")
    if not isinstance(path, str) or not isinstance(row.get("source"), str):
        return "malformed row"
    norm = path.replace("\\", "/")
    base = norm.rsplit("/", 1)[-1]
    if row.get("repo") not in limits["allowed_repos"]:
        return "repo not allowed"
    if (not norm.endswith(".py") or base in ("__init__.py", "conftest.py")
            or base.startswith("test_")
            or any(s.startswith("tests") for s in norm.split("/")[:-1])):
        return "not a source module"
    if is_protected(norm, limits["protected_globs"]):
        return "protected path"
    count = _line_count(row)
    if count > limits["max_lines"]:
        return "over the size cap"
    if count < MIN_LINES:
        return "under the minimum size"
    tests = row.get("tests")
    if not isinstance(tests, list):
        return "test references unknown"
    if tests:
        return "already has a test"
    bad = impurity(row["source"], limits["allow_file_io"])
    if bad:
        return f"not pure: {bad}"
    if not _has_public(row["source"]):
        return "no public function or class"
    return None


def plan_lane_tasks(rows, cfg, done_today: int = 0) -> list[Task]:
    """Up to min(per_pass, per_day - done_today) tasks, smallest source first, then path."""
    limits = lane_limits(cfg)
    done = done_today if isinstance(done_today, int) and not isinstance(done_today, bool) else 0
    room = min(limits["per_pass"], limits["per_day"] - max(0, done))
    if room <= 0:
        return []
    found = []
    for row in rows or []:
        if explain(row, limits) is None:
            path = row["path"].replace("\\", "/")
            tp = row.get("test_path")
            found.append(Task(row["repo"], path, module_slug(path), _line_count(row),
                              tp if isinstance(tp, str) and tp else derive_test_path(path)))
    found.sort(key=lambda t: (t.lines, t.path, t.repo))
    return found[:room]
