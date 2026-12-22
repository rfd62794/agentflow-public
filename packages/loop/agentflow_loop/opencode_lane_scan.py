"""OpenCode lane scan for GENERATED tests: an import allowlist, attribute-chain rules and
tmp_path provenance (opencode_lane_tmp). `extra_scan(tree)` returns a REJECT reason or None."""

from __future__ import annotations

import ast
import re

from agentflow_loop.opencode_lane_plan import _aliases, _resolve
from agentflow_loop.opencode_lane_tmp import LOCAL_TOPS, _const_num, _const_str, _Tmp

# Generated tests are a model's output run with real code. The scan below is BEST EFFORT
# static analysis, NOT a sandbox: the real controls are the scrubbed environment, the
# wall-clock kill, the tmp cwd and the human review of every draft PR. It is an import
# ALLOWLIST (anything not named is rejected) plus attribute-chain and tmp-path rules.
ALLOWED_IMPORTS = frozenset({
    "pytest", "dataclasses", "typing", "enum", "collections", "itertools", "functools", "re",
    "json", "math", "datetime", "time", "textwrap", "string", "types", "contextlib", "io",
    "pathlib", "os", "sys", "unittest", "sqlite3", "threading", "__future__"})
OS_ALLOWED = frozenset({"path", "sep", "linesep", "name", "fspath", "utime", "stat", "getcwd",
                        "listdir", "getpid", "walk", "scandir", "makedirs", "mkdir"})
# Modules whose string-evaluating members (get_type_hints/ForwardRef, make_dataclass,
# singledispatch.register, string.Formatter...) must stay out: an ALLOWLIST of members.
TYPING_OK = frozenset({
    "Any", "AnyStr", "Annotated", "Callable", "ClassVar", "Final", "Generic", "Literal",
    "NoReturn", "Never", "Optional", "ParamSpec", "Protocol", "Self", "Text", "TypeAlias",
    "TypeVar", "Union", "NewType", "NamedTuple", "TypedDict", "TYPE_CHECKING", "cast", "overload",
    "final", "runtime_checkable", "no_type_check", "List", "Dict", "Set", "FrozenSet", "Tuple",
    "Type", "Deque", "DefaultDict", "OrderedDict", "Counter", "ChainMap", "Iterable", "Iterator",
    "Generator", "Sequence", "MutableSequence", "Mapping", "MutableMapping", "AbstractSet",
    "MutableSet", "Collection", "Container", "Hashable", "Sized", "Reversible", "Awaitable",
    "Coroutine", "AsyncIterator", "AsyncIterable", "AsyncGenerator", "ContextManager",
    "AsyncContextManager", "IO", "TextIO", "BinaryIO", "Pattern", "Match", "KeysView",
    "ValuesView", "ItemsView", "Concatenate", "TypeGuard", "Unpack", "TypeVarTuple", "Required",
    "NotRequired", "LiteralString", "SupportsInt", "SupportsFloat", "SupportsAbs",
    "SupportsIndex", "SupportsBytes", "SupportsComplex", "SupportsRound"})
DATACLASSES_OK = frozenset({"dataclass", "field", "fields", "asdict", "astuple", "replace",
                            "is_dataclass", "FrozenInstanceError", "InitVar", "MISSING", "KW_ONLY"})
STRING_OK = frozenset({"ascii_letters", "ascii_lowercase", "ascii_uppercase", "digits",
                       "hexdigits", "octdigits", "punctuation", "printable", "whitespace",
                       "capwords"})
FUNCTOOLS_OK = frozenset({"reduce", "wraps", "lru_cache", "cache", "cached_property",
                          "total_ordering", "cmp_to_key", "update_wrapper"})
MEMBERS_OK = {"typing": TYPING_OK, "dataclasses": DATACLASSES_OK, "string": STRING_OK,
              "functools": FUNCTOOLS_OK}
# ForwardRef internals that evaluate a string annotation (also dangerous on any receiver).
EVAL_ATTRS = frozenset({"_evaluate", "__forward_arg__", "__forward_code__", "__forward_value__",
                        "__forward_evaluated__", "__annotate__", "__args__", "evaluate_forward_ref",
                        "get_type_hints", "make_dataclass"})
SYS_ALLOWED = frozenset({"platform", "version_info", "version", "maxsize", "byteorder",
                         "meta_path"})
PATHLIB_OK = frozenset({"Path", "PurePath", "PurePosixPath", "PureWindowsPath"})
THREADING_OK = frozenset({"Event", "Lock", "RLock", "Condition", "Semaphore", "BoundedSemaphore",
                          "Barrier", "current_thread", "get_ident", "local"})
PYTEST_BANNED = frozenset({"importorskip", "main", "exit", "console_main", "cmdline"})
TYPES_BANNED = frozenset({"FunctionType", "CodeType", "LambdaType"})
# A module reference that must only be used as the base of an allowed attribute.
MODREFS = frozenset({"os", "posix", "nt", "sys", "subprocess", "builtins", "shutil"})
# Names that are dangerous on ANY receiver (module reached through a list, dict, lambda...).
UNCOND_ATTRS = frozenset({"system", "popen", "startfile", "fork", "forkpty", "killpg", "_exit",
                          "fdopen", "putenv", "unsetenv", "environ", "environb", "getenv",
                          "getenvb", "chdir", "fchdir", "rmtree", "importorskip",
                          "enable_load_extension", "load_extension", "__dict__", "__globals__",
                          "__builtins__", "__subclasses__", "__code__", "__closure__",
                          "__loader__", "__spec__", "__bases__", "__base__", "__mro__",
                          "__getattribute__", "__reduce__", "__reduce_ex__", "subprocess_exec",
                          "subprocess_shell", "create_subprocess_exec",
                          "create_subprocess_shell", *EVAL_ATTRS})
_EXEC_SPAWN = re.compile(r"^(?:exec[lv]p?e?|spawn[lv]p?e?|posix_spawnp?|_?spawn\w*)$")
# Extra segments banned inside a chain rooted at a stdlib module (not at a local module,
# whose public functions may legitimately be called remove/open/replace).
STDLIB_SEG_BANNED = frozenset({"remove", "unlink", "rmdir", "rename", "replace", "kill", "open",
                               "expanduser"})
BANNED_FUNCS = frozenset({"operator.attrgetter", "operator.methodcaller", "functools.partial",
                          "functools.partialmethod", "pathlib.Path.home", "pathlib.Path.cwd",
                          "os.path.expanduser", "os.getlogin", "itertools.cycle",
                          "itertools.count"})
TMP_ONLY_CALLS = frozenset({"os.walk", "os.listdir", "os.scandir", "os.makedirs", "os.mkdir",
                            "os.utime", "os.stat"})
# SQL that writes to another file: ATTACH ... AS, VACUUM INTO.
SQL_FILE = re.compile(r"\battach\b[^;]*\bas\b|\bvacuum\s+into\b", re.I | re.S)
_SQL_COMMENT = re.compile(r"/\*.*?\*/|--[^\n]*", re.S)
SQL_EXEC = frozenset({"execute", "executemany", "executescript"})
PATH_READERS = frozenset({"rglob", "glob", "iterdir"})
PATCH_BANNED_ROOTS = frozenset({"os", "posix", "nt", "shutil", "subprocess", "sys", "builtins",
                                "socket", "pathlib", "tempfile", "ctypes", "io", "threading",
                                "asyncio", "importlib", "sqlite3"})
SLEEP_MAX_S = 2
BIG = 10 ** 7
BANNED_ATTRS = UNCOND_ATTRS      # kept name: the dunder family is part of the set
BANNED_CALL_NAMES = frozenset({"globals", "vars", "locals", "__import__", "eval", "exec",
                               "compile", "breakpoint", "input", "exit", "quit"})
PATH_MUTATORS = frozenset({"write_text", "write_bytes", "mkdir", "unlink", "rmdir", "rename",
                           "replace", "touch", "symlink_to", "hardlink_to", "chmod"})
PATH_TARGETED = frozenset({"rename", "replace", "symlink_to", "hardlink_to"})
def _target_root(first, aliases):
    """(dotted root, full) of a monkeypatch target: a string path or a resolvable name."""
    if first is None:
        return None, None
    text = _const_str(first)
    full = text if text is not None else _resolve(first, aliases)
    return (full.split(".")[0], full) if full else (None, None)


SYS_PATCH = frozenset({"platform", "meta_path", "argv", "stdout", "stderr", "version_info"})


def _patch_reason(node, attr, first, aliases) -> str | None:
    """monkeypatch.set/del attr/item on os/sys/time/io/Path...: allowed only as a literal
    attribute name (the replacement is itself scanned test code) or sys.modules items."""
    root, full = _target_root(first, aliases)
    tail = (full or "").split(".")[-1]
    if tail in ("os", "posix", "nt", "sys") and root not in ("os", "sys"):
        root = full = "sys" if tail == "sys" else "os"
    if root not in PATCH_BANNED_ROOTS:
        return None
    if full == "sys.modules" and attr in ("setitem", "delitem"):
        return None
    obj, name = full, None
    if attr in ("setattr", "delattr"):
        if _const_str(first) is not None:
            obj, _, name = full.rpartition(".")
        elif len(node.args) > 1:
            name = _const_str(node.args[1])
    if name and not name.startswith("__") and name not in UNCOND_ATTRS             and not _EXEC_SPAWN.match(name):
        if obj in ("os", "time", "io", "threading", "sqlite3", "pathlib.Path"):
            return None
        if obj == "sys" and name in SYS_PATCH:
            return None
    return f"monkeypatch.{attr} on {full}"


def _call_scan(node, aliases, tmp, exempt) -> str | None:
    """REJECT reason for one Call node."""
    fn = node.func
    full = _resolve(fn, aliases) if isinstance(fn, (ast.Name, ast.Attribute)) else None
    first = node.args[0] if node.args else None
    if full in BANNED_FUNCS:
        return f"calls {full}"
    if isinstance(fn, ast.Name) and fn.id in ("getattr", "setattr", "delattr"):
        name = node.args[1] if len(node.args) > 1 else None
        text = _const_str(name) if name is not None else None
        if text is None or text.startswith("__") or text in UNCOND_ATTRS or text in MODREFS                 or text in SQL_EXEC:
            return f"{fn.id} with a non-literal or dangerous name"
    if full in TMP_ONLY_CALLS and tmp.depth(first) is None:
        return f"calls {full} on a path not provably under tmp_path"
    if isinstance(fn, ast.Attribute) and fn.attr in SQL_EXEC:
        sql = first if first is not None else next((k.value for k in node.keywords), None)
        if not (isinstance(sql, ast.Constant) and isinstance(sql.value, str)):
            return f".{fn.attr}() with SQL that is not a plain string constant"
        if SQL_FILE.search(_SQL_COMMENT.sub(" ", sql.value)):
            return "sqlite ATTACH / VACUUM INTO writes another file"
    if full == "time.sleep":
        secs = _const_num(first)
        if secs is None or secs > SLEEP_MAX_S:
            return f"time.sleep over {SLEEP_MAX_S} s (or not a constant)"
    if full == "itertools.repeat" and len(node.args) < 2 and not node.keywords:
        return "calls itertools.repeat without a bound"
    if full == "sqlite3.connect":
        target = first
        for kw in node.keywords:
            if kw.arg == "database":
                target = kw.value
        memory = isinstance(target, ast.Constant) and target.value == ":memory:"
        if not memory and tmp.depth(target) is None:
            return "sqlite3.connect on a path not provably under tmp_path"
    if isinstance(fn, ast.Name) and fn.id == "range" and any(
            (_const_num(a) or 0) > BIG for a in node.args):
        return f"range() over {BIG}"
    if isinstance(fn, ast.Name) and fn.id == "open":
        target = first
        for kw in node.keywords:
            if kw.arg == "file":
                target = kw.value
        if tmp.depth(target) is None and not tmp.own_source(target):
            return "open() on a path not provably under tmp_path"
    if isinstance(fn, ast.Attribute):
        if fn.attr in PATH_READERS and tmp.depth(fn.value) is None:
            return f"calls .{fn.attr}() on a path not provably under tmp_path"
        if fn.attr in ("glob", "rglob") and tmp.depth(fn.value) is not None and not (
                first is not None and not node.keywords and tmp.pattern_ok(first)):
            return f"calls .{fn.attr}() with a pattern that is not literal and relative"
        if fn.attr in ("setattr", "setitem", "delattr", "delitem", "setenv", "delenv", "chdir",
                       "syspath_prepend") and isinstance(fn.value, ast.Name) \
                and fn.value.id == "monkeypatch":
            if fn.attr in ("chdir", "syspath_prepend"):
                return f"monkeypatch.{fn.attr}"
            if fn.attr in ("setenv", "delenv"):
                key = _const_str(first) if first is not None else None
                if key is None or not key.startswith("AGENTFLOW_"):
                    return f"monkeypatch.{fn.attr} (only AGENTFLOW_* names)"
                value = node.args[1] if len(node.args) > 1 else next(
                    (k.value for k in node.keywords if k.arg == "value"), None)
                if fn.attr == "setenv" and (value is None or (
                        tmp.depth(value) is None and not _flag_literal(value))):
                    return "monkeypatch.setenv with a value that is not tmp_path-derived or a flag"
            elif first is not None:
                bad = _patch_reason(node, fn.attr, first, aliases)
                if bad:
                    return bad
                exempt.update(id(n) for n in ast.walk(first))
    return None


_FLAG = re.compile(r"^(?:\d+|true|false|yes|no|on|off)$", re.I)


def _flag_literal(node) -> bool:
    """A non-path setting value: a number or boolean word (not '' or a relative path)."""
    text = _const_str(node)
    return text is not None and bool(_FLAG.match(text))


def _import_reason(node, aliases) -> str | None:
    if isinstance(node, ast.Import):
        pairs = [(a.name, a.name) for a in node.names]
    elif node.level or not node.module:
        return "relative import"
    else:
        pairs = [(node.module, f"{node.module}.{a.name}") for a in node.names]
        if any(a.name == "*" for a in node.names):
            return f"star import from {node.module}"
    for module, full in pairs:
        top = module.split(".")[0]
        if top.startswith(LOCAL_TOPS):
            continue
        if top not in ALLOWED_IMPORTS:
            return f"imports {module} (not on the import allowlist)"
        if top == "os" and module not in ("os", "os.path"):
            return f"imports {module}"
        if top == "collections" and module not in ("collections", "collections.abc"):
            return f"imports {module}"
        if top == "unittest" and module not in ("unittest", "unittest.mock"):
            return f"imports {module}"
        bad = _chain_reason(full)
        if bad:
            return f"imports {full} ({bad})"
    return None


def _chain_reason(full: str) -> str | None:
    """Check EVERY segment of an alias-resolved dotted name rooted at a known module."""
    parts = full.split(".")
    root, rest = parts[0], parts[1:]
    local = root.startswith(LOCAL_TOPS)
    if not rest or not (local or root in ALLOWED_IMPORTS or root in MODREFS):
        return None
    if root in MODREFS and root not in ("os", "sys"):
        return f"uses {full}"
    first = rest[0]
    if root == "os" and first not in OS_ALLOWED:
        return f"uses os.{first}"
    if root == "sys" and first not in SYS_ALLOWED:
        return f"uses sys.{first}"
    if root == "pathlib" and first not in PATHLIB_OK:
        return f"uses pathlib.{first}"
    if root == "io" and first not in ("StringIO", "BytesIO"):
        return f"uses io.{first}"
    if root == "threading" and first not in THREADING_OK:
        return f"uses threading.{first}"
    if root in MEMBERS_OK and first not in MEMBERS_OK[root]:
        return f"uses {root}.{first} (evaluates strings or is not on the member allowlist)"
    if root == "pytest" and first in PYTEST_BANNED:
        return f"uses pytest.{first}"
    if root == "types" and first in TYPES_BANNED:
        return f"uses types.{first}"
    if root == "unittest" and first != "mock":
        return f"uses unittest.{first}"
    for i, seg in enumerate(rest):
        if seg in ("os", "posix", "nt"):
            nxt = rest[i + 1] if i + 1 < len(rest) else None
            if nxt is not None and nxt not in OS_ALLOWED:
                return f"reaches os.{nxt} through {full}"
            if nxt is None and i > 0:
                return f"reaches os through {full}"
        elif seg == "sys":
            nxt = rest[i + 1] if i + 1 < len(rest) else None
            if nxt is None or nxt not in SYS_ALLOWED:
                return f"reaches sys through {full}"
        elif seg in MODREFS or seg in UNCOND_ATTRS or _EXEC_SPAWN.match(seg):
            return f"uses {full}"
        elif not local and seg in STDLIB_SEG_BANNED:
            return f"uses {full}"
    return None


def _modref(node, aliases) -> bool:
    """Does this Name/Attribute denote os/posix/nt/sys/subprocess/... itself?"""
    if isinstance(node, ast.Attribute):
        return node.attr in MODREFS
    if isinstance(node, ast.Name):
        return aliases.get(node.id, node.id).split(".")[-1] in MODREFS
    return False


def _mutator_reason(node, tmp) -> str | None:
    """One `.write_text`-like attribute (called OR held as a bound reference)."""
    par = tmp.parent.get(node)
    call = par if isinstance(par, ast.Call) and par.func is node else None
    attr = node.attr
    if attr in ("replace", "rename") and call is not None and (
            len(call.args) != 1 or call.keywords):
        return None                                  # str/datetime replace(old, new)
    if attr in ("replace", "rename") and isinstance(node.value, (ast.Constant, ast.JoinedStr)):
        return None
    if tmp.depth(node.value) is None:
        return f"uses .{attr} on a path not provably under tmp_path"
    if attr in PATH_TARGETED and (call is None or tmp.depth(call.args[0] if call.args else None)
                                  is None):
        return f"uses .{attr} with a target not provably under tmp_path"
    return None


def _loop_reason(node) -> str | None:
    """`while True` with no break/return, or a huge constant allocation or loop."""
    if isinstance(node, ast.While) and isinstance(node.test, ast.Constant) and node.test.value:
        stack = list(node.body)
        while stack:
            cur = stack.pop()
            if isinstance(cur, (ast.Break, ast.Return)):
                return None
            if not isinstance(cur, (ast.While, ast.For, ast.AsyncFor, ast.FunctionDef, ast.Lambda)):
                stack.extend(ast.iter_child_nodes(cur))
            elif isinstance(cur, (ast.While, ast.For)):
                stack.extend(cur.orelse)
        return "while True without a break"
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult):
        left, right = _const_num(node.left), _const_num(node.right)
        if (left is not None and left > BIG and right is None) or (
                right is not None and right > BIG and left is None):
            return f"repeats a value more than {BIG} times"
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Pow):
        right = _const_num(node.right)
        if isinstance(node.right, ast.BinOp) and isinstance(node.right.op, ast.Pow) \
                or (right is not None and right > 10000):
            return "huge exponent"
    return None


def extra_scan(tree) -> str | None:
    """REJECT reason for what a generated test must not do: import anything off the allowlist,
    reach os/sys/subprocess through an attribute chain, list, dict or lambda, write or read
    outside pytest's tmp_path, poke the environment, or spin forever. Best effort static
    analysis, NOT a sandbox (see the module comment above)."""
    aliases = _aliases(tree)
    tmp = _Tmp(tree, aliases)
    exempt: set = set()
    nodes = list(ast.walk(tree))
    for node in nodes:                       # pass 1: calls (also marks monkeypatch targets)
        if isinstance(node, ast.Call):
            bad = _call_scan(node, aliases, tmp, exempt)
            if bad:
                return bad
    for node in nodes:
        if id(node) in exempt:
            continue
        bad = _loop_reason(node)
        if bad:
            return bad
        if isinstance(node, ast.Constant) and isinstance(node.value, str)                 and SQL_FILE.search(_SQL_COMMENT.sub(" ", node.value)):
            return "sqlite ATTACH / VACUUM INTO writes another file"
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            bad = _import_reason(node, aliases)
            if bad:
                return bad
        elif isinstance(node, ast.Attribute):
            par = tmp.parent.get(node)
            if node.attr in SQL_EXEC and not (isinstance(par, ast.Call) and par.func is node):
                return f"uses .{node.attr} other than as a direct call"
            if node.attr in UNCOND_ATTRS or _EXEC_SPAWN.match(node.attr):
                return f"uses .{node.attr}"
            if node.attr in PATH_MUTATORS:
                bad = _mutator_reason(node, tmp)
                if bad:
                    return bad
            if node.attr in ("read_text", "read_bytes", "open") \
                    and tmp.depth(node.value) is None and not tmp.own_source(node.value):
                return f"reads .{node.attr}() outside tmp_path"
        if isinstance(node, (ast.Attribute, ast.Name)) \
                and isinstance(getattr(node, "ctx", None), ast.Load):
            full = _resolve(node, aliases)
            if full and isinstance(node, ast.Attribute) and not isinstance(
                    tmp.parent.get(node), ast.Attribute):
                bad = _chain_reason(full) if _root_in(node, aliases) else None
                if bad:
                    return bad
            elif full and isinstance(node, ast.Name) and full != node.id:
                bad = _chain_reason(full)
                if bad:
                    return bad
            if isinstance(node, ast.Name) and node.id in BANNED_CALL_NAMES:
                return f"uses {node.id}"
            if node.__class__ is ast.Name and node.id in ("tmpdir", "tmpdir_factory"):
                return "legacy tmpdir fixture"
            if _modref(node, aliases):
                par = tmp.parent.get(node)
                if isinstance(par, ast.Attribute) and par.value is node:
                    kind = (aliases.get(node.id, node.id) if isinstance(node, ast.Name)
                            else node.attr).split(".")[-1]
                    if par.attr not in (SYS_ALLOWED if kind == "sys" else
                                        OS_ALLOWED if kind in ("os", "posix", "nt") else ()):
                        return f"uses .{par.attr} on a module reference"
                elif not isinstance(par, (ast.Assign, ast.AnnAssign)):
                    return "module reference (os/sys/...) used as a value"
    return None


def _root_in(node, aliases) -> bool:
    while isinstance(node, ast.Attribute):
        node = node.value
    return isinstance(node, ast.Name) and node.id in aliases
