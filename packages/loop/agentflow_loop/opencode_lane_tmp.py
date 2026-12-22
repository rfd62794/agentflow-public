"""Tmp-path provenance for the OpenCode lane scan (see opencode_lane_scan): which path
expressions are PROVABLY inside pytest's tmp_path. Best effort static analysis, not a sandbox."""

from __future__ import annotations

import ast
import itertools
import re

from agentflow_loop.opencode_lane_plan import _resolve

LOCAL_TOPS = ("agentflow_", "directive_queue_mcp", "devin_cli_mcp")
_ABS_PATH = re.compile(r"^(?:[\\/]|[A-Za-z]:|~)")
_SEP = re.compile(r"[\\/]")
TMP_FIXTURES = frozenset({"tmp_path"})
_UNKNOWN = object()
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_READ_ONLY = frozenset({"len", "enumerate", "zip", "sorted", "list", "tuple", "set", "frozenset",
                        "reversed", "min", "max", "sum", "any", "all", "range"})
_DYNAMIC = frozenset({"globals", "locals", "vars", "exec", "eval", "setattr"})


def _const_str(node):
    """The value of a constant string expression (literals, `+`, plain f-strings), else None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _const_str(node.left), _const_str(node.right)
        return None if left is None or right is None else left + right
    if isinstance(node, ast.JoinedStr) and all(
            isinstance(v, ast.Constant) and isinstance(v.value, str) for v in node.values):
        return "".join(v.value for v in node.values)
    return None


def _bad_component(text: str, first: bool = True) -> bool:
    return (first and bool(_ABS_PATH.match(text))) or ".." in _SEP.split(text)


def _const_num(node):
    """Value of a constant numeric expression (+ - * / ** on literals), else None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) \
            and not isinstance(node.value, bool):
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        v = _const_num(node.operand)
        return None if v is None else (-v if isinstance(node.op, ast.USub) else v)
    if isinstance(node, ast.BinOp):
        left, right = _const_num(node.left), _const_num(node.right)
        if left is None or right is None:
            return None
        try:
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if isinstance(node.op, ast.Div):
                return left / right
            if isinstance(node.op, ast.Pow) and abs(right) <= 64:
                return left ** right
        except (ArithmeticError, OverflowError, ValueError):
            return None
    return None


class _Elem:
    """Binding source: one element of the iterable `iter` (a `for` loop variable)."""

    def __init__(self, iter_node):
        self.iter = iter_node


class _Tmp:
    """Which path expressions are PROVABLY inside a pytest tmp_path root. `depth(node)` is the
    number of path components known to lie below the root (0 = the root itself, so `.parent`,
    `with_name` and `..` on it escape) or None when not provable. Names are resolved per
    function scope through ALL their bindings (any unknown binding, loop target, `d /= x`,
    tuple unpack... makes the name unprovable); helper parameters through EVERY call site."""

    def __init__(self, tree, aliases):
        self.aliases = aliases
        self.parent = {c: p for p in ast.walk(tree) for c in ast.iter_child_nodes(p)}
        self.bind: dict = {}
        self.params: dict = {}
        self.funcs: dict = {}
        self.calls: dict = {}
        self.loaded: set = set()
        self.cache: dict = {}
        self.busy: set = set()
        self.ret_busy: set = set()
        self.fixture_ret: dict = {}
        for node in ast.walk(tree):
            self._collect(node)
        self._fixtures(tree)
        self._mutation_evidence(tree)

    def _mutation_evidence(self, tree):
        """Names whose list/set value may be mutated, aliased or escape anywhere in the module
        (by NAME, across scopes), and mutable literals used as argument defaults. Such a list
        is not a provable literal; tuples are immutable and exempt."""
        self.mutated: set = set()
        self.mut_nodes: set = set()
        self.dynamic = False
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)                     and node.func.id in _DYNAMIC:
                self.dynamic = True
            if isinstance(node, (ast.Global, ast.Nonlocal)):
                self.mutated.update(node.names)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                dflt = [*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)]
                self.mut_nodes.update(id(d) for d in dflt if not isinstance(d, ast.Tuple))
            if not (isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)):
                continue
            par = self.parent.get(node)
            ok = (isinstance(par, (ast.For, ast.AsyncFor, ast.comprehension)) and par.iter is node)                 or (isinstance(par, ast.Call) and node in par.args and isinstance(par.func, ast.Name)
                    and par.func.id in _READ_ONLY)                 or (isinstance(par, ast.Subscript) and par.value is node
                    and isinstance(par.ctx, ast.Load))                 or isinstance(par, ast.Compare)
            if not ok:
                self.mutated.add(node.id)

    def _mutable_name(self, node) -> bool:
        """True when a name bound to anything but a tuple may have been changed behind our back."""
        if self.dynamic:
            return True
        if node.id not in self.mutated:
            return False
        return any(not isinstance(s, ast.Tuple) for s in self._sources(node))

    def scope(self, node):
        node = self.parent.get(node)
        while node is not None and not isinstance(node, _SCOPES):
            node = self.parent.get(node)
        return node

    def _add(self, scope, name, source):
        self.bind.setdefault((scope, name), []).append(source)

    def _targets(self, target, scope, source=_UNKNOWN):
        if isinstance(target, ast.Name):
            self._add(scope, target.id, source)
        elif isinstance(target, (ast.Tuple, ast.List)):
            for sub in target.elts:
                self._targets(sub, scope)
        elif isinstance(target, ast.Starred):
            self._targets(target.value, scope)

    def _collect(self, node):
        scope = self.scope(node)
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, (ast.Tuple, ast.List)) and isinstance(node.value, (ast.Tuple, ast.List)) \
                        and len(t.elts) == len(node.value.elts) \
                        and not any(isinstance(e, ast.Starred) for e in (*t.elts, *node.value.elts)):
                    for sub, val in zip(t.elts, node.value.elts):
                        self._targets(sub, scope, val)
                elif isinstance(t, (ast.Tuple, ast.List)) and isinstance(node.value, ast.Call):
                    for sub in t.elts:                 # `lock, reason = module_fn(tmp...)`
                        self._targets(sub, scope, node.value)
                else:
                    self._targets(t, scope, node.value)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            self._targets(node.target, scope, node.value)
        elif isinstance(node, (ast.For, ast.comprehension)) and isinstance(node.target, ast.Name):
            self._targets(node.target, scope, _Elem(node.iter))      # `for n in ('a', 'b')`
        elif isinstance(node, (ast.For, ast.comprehension)) and isinstance(
                node.target, ast.Tuple) and len(node.target.elts) == 2 and isinstance(
                node.target.elts[0], ast.Name) and isinstance(node.iter, ast.Call)                 and isinstance(node.iter.func, ast.Name) and node.iter.func.id == "enumerate":
            self._targets(node.target.elts[0], scope, ast.Constant(value=0))   # the int index
            self._targets(node.target.elts[1], scope)
        elif isinstance(node, (ast.AugAssign, ast.For, ast.AsyncFor, ast.comprehension)):
            self._targets(node.target, scope)
        elif isinstance(node, ast.NamedExpr):
            self._targets(node.target, scope)
        elif isinstance(node, ast.withitem) and node.optional_vars is not None:
            self._targets(node.optional_vars, scope)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            self._add(scope, node.name, _UNKNOWN)
        elif isinstance(node, (ast.Delete, ast.Global, ast.Nonlocal)):
            for name in getattr(node, "names", []):
                self._add(scope, name, _UNKNOWN)
        elif isinstance(node, (ast.ClassDef,)):
            self._add(scope, node.name, _UNKNOWN)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self._add(scope, node.name, _UNKNOWN)
            self.funcs.setdefault(node.name, []).append(node)
            args = (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)
            for a in (*args, node.args.vararg, node.args.kwarg):
                if a is not None:
                    self.params[(node, a.arg)] = a
        elif isinstance(node, ast.Lambda):
            for a in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs,
                      node.args.vararg, node.args.kwarg):
                if a is not None:
                    self._add(node, a.arg, _UNKNOWN)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            self.calls.setdefault(node.func.id, []).append(node)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            par = self.parent.get(node)
            if not (isinstance(par, ast.Call) and par.func is node):
                self.loaded.add(node.id)

    @staticmethod
    def _is_test(fn) -> bool:
        return fn.name.startswith("test") or any(
            "fixture" in ast.dump(d) for d in fn.decorator_list)

    def _fixtures(self, tree):
        for fn in ast.walk(tree):
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                    and any("fixture" in ast.dump(d) for d in fn.decorator_list):
                rets = [n.value for n in ast.walk(fn) if isinstance(n, (ast.Return, ast.Yield))
                        and n.value is not None and self.scope(n) is fn]
                self.fixture_ret.setdefault(fn.name, []).append((fn, rets))

    def _param(self, fn, name) -> int | None:
        if self._is_test(fn):
            if name in TMP_FIXTURES:
                return 0
            outs = []
            for _fn, rets in self.fixture_ret.get(name, ()):
                outs += [self.depth(r) for r in rets] or [None]
            return None if not outs or None in outs else min(outs)
        if fn.name in self.loaded:
            return None                       # passed around as a value: call sites unknown
        node_args = [a.arg for a in (*fn.args.posonlyargs, *fn.args.args)]
        outs = []
        for call in self.calls.get(fn.name, ()):
            arg = None
            if name in node_args and node_args.index(name) < len(call.args) \
                    and not any(isinstance(a, ast.Starred) for a in call.args):
                arg = call.args[node_args.index(name)]
            for kw in call.keywords:
                if kw.arg == name:
                    arg = kw.value
            outs.append(self.depth(arg) if arg is not None else None)
        return None if not outs or None in outs else min(outs)

    def _name(self, node) -> int | None:
        scope = self.scope(node)
        while True:
            key = (scope, node.id)
            if key in self.cache:
                return self.cache[key]
            if key in self.busy:
                return None
            self.busy.add(key)
            try:
                found, out = False, None
                if scope is not None and key in self.params and not isinstance(scope, ast.Lambda):
                    found, out = True, self._param(scope, node.id)
                if key in self.bind:
                    srcs = self.bind[key]
                    vals = [None if s is _UNKNOWN else self.depth(s) for s in srcs]
                    if found:
                        vals.append(out)
                    found, out = True, (None if None in vals else min(vals))
            finally:
                self.busy.discard(key)
            if found:
                self.cache[key] = out
                return out
            if scope is None:
                return None
            scope = self.scope(scope)

    def literals(self, node, seen=frozenset()) -> list | None:
        """Every string a path component can evaluate to, when ALL of them are literal (string
        and int constants, `+`, `str()`, f-strings and names bound only to such values), else
        None: a component fed by a dict lookup, helper call, `*args` or a parameter is unknown."""
        text = _const_str(node)
        if text is not None:
            return [text]
        if isinstance(node, ast.Constant) and isinstance(node.value, int)                 and not isinstance(node.value, bool):
            return [str(node.value)]
        if isinstance(node, _Elem):
            return self._items(node.iter, seen)
        if isinstance(node, ast.Name):
            return self._union(self._sources(node), id(node), seen, self.literals)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            parts = [self.literals(node.left, seen), self.literals(node.right, seen)]
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name)                 and node.func.id == "str" and len(node.args) == 1 and not node.keywords:
            return self.literals(node.args[0], seen)
        elif isinstance(node, ast.JoinedStr):
            parts = [[v.value] if isinstance(v, ast.Constant) else
                     (self.literals(v.value, seen) if not v.format_spec and v.conversion == -1
                      else None) for v in node.values]
        else:
            return None
        if any(p is None for p in parts):
            return None
        combos = ["".join(c) for c in itertools.islice(itertools.product(*parts), 64)]
        return combos or [""]

    def _union(self, srcs, key, seen, fn) -> list | None:
        if not srcs or key in seen or any(src is _UNKNOWN for src in srcs):
            return None
        outs: list = []
        for src in srcs:
            sub = fn(src, seen | {key})
            if sub is None:
                return None
            outs += sub
        return outs

    def _items(self, node, seen) -> list | None:
        """Literal strings of the ELEMENTS of a list/tuple/set, a constant range or a name
        bound (or passed) only to such containers."""
        if isinstance(node, (ast.List, ast.Set)) and id(node) in self.mut_nodes:
            return None                       # a mutable default argument is shared state
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)) and not any(
                isinstance(e, ast.Starred) for e in node.elts):
            outs: list = []
            for elt in node.elts:
                sub = self.literals(elt, seen)
                if sub is None:
                    return None
                outs += sub
            return outs
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)                 and node.func.id == "range" and node.args and not node.keywords                 and all(_const_num(a) is not None for a in node.args):
            return ["0"]
        if isinstance(node, ast.Name):
            if self._mutable_name(node):
                return None
            return self._union(self._sources(node), id(node), seen, self._items)
        return None

    def operand(self, node):
        """(extra depth, ok) for the right side of `/` or a joinpath argument: only literal,
        `..`-free, non-absolute components are provable."""
        vals = self.literals(node)
        if vals is None or any(_bad_component(v) for v in vals):
            return 0, False
        return min(len([p for p in _SEP.split(v) if p and p != "."]) for v in vals), True

    def pattern_ok(self, node) -> bool:
        """A glob pattern that is literal, relative and `..`-free."""
        vals = self.literals(node)
        return vals is not None and not any(_bad_component(v) for v in vals)

    def _sources(self, node):
        """The expressions a name can hold: its bindings in the nearest scope that binds it,
        or (for a helper parameter) the default and every call-site argument."""
        scope = self.scope(node)
        while True:
            key = (scope, node.id)
            if key in self.bind or key in self.params:
                srcs = list(self.bind.get(key, ()))
                if key in self.params:
                    got = self._param_nodes(scope, node.id)
                    srcs += got if got is not None else [_UNKNOWN]
                return srcs
            if scope is None:
                return ()
            scope = self.scope(scope)

    @staticmethod
    def _parametrized(fn, name) -> list | None:
        """The literal values `@pytest.mark.parametrize` feeds to a test parameter."""
        outs: list = []
        for deco in fn.decorator_list:
            if not (isinstance(deco, ast.Call) and isinstance(deco.func, ast.Attribute)
                    and deco.func.attr == "parametrize" and len(deco.args) >= 2):
                continue
            names = deco.args[0]
            if isinstance(names, (ast.List, ast.Tuple)):
                keys = [_const_str(e) for e in names.elts]
            else:
                text = _const_str(names)
                keys = None if text is None else [k.strip() for k in text.split(",")]
            vals = deco.args[1]
            if keys is None or name not in keys or not isinstance(vals, (ast.List, ast.Tuple)):
                continue
            idx = keys.index(name)
            for el in vals.elts:
                if len(keys) == 1:
                    outs.append(el)
                elif isinstance(el, (ast.List, ast.Tuple)) and len(el.elts) == len(keys)                         and not any(isinstance(e, ast.Starred) for e in el.elts):
                    outs.append(el.elts[idx])
                else:
                    return None
        return outs or None

    def _param_nodes(self, fn, name) -> list | None:
        if isinstance(fn, ast.Lambda):
            return None
        if self._is_test(fn):
            return self._parametrized(fn, name)
        if fn.name in self.loaded:
            return None
        pos = [a.arg for a in (*fn.args.posonlyargs, *fn.args.args)]
        default = None
        if name in pos:
            ofs = len(pos) - len(fn.args.defaults)
            if pos.index(name) >= ofs:
                default = fn.args.defaults[pos.index(name) - ofs]
        for a, d in zip(fn.args.kwonlyargs, fn.args.kw_defaults):
            if a.arg == name:
                default = d
        if name not in pos and name not in [a.arg for a in fn.args.kwonlyargs]:
            return None
        outs, calls = [], self.calls.get(fn.name, ())
        for call in calls:
            if any(isinstance(a, ast.Starred) for a in call.args) or any(
                    k.arg is None for k in call.keywords):
                return None
            arg = call.args[pos.index(name)] if name in pos and pos.index(name) < len(
                call.args) else None
            for kw in call.keywords:
                if kw.arg == name:
                    arg = kw.value
            arg = arg if arg is not None else default
            if arg is None:
                return None
            outs.append(arg)
        return outs or None

    def _unwrap(self, node):
        while isinstance(node, ast.Call) and isinstance(node.func, (ast.Name, ast.Attribute)) \
                and len(node.args) == 1 and not node.keywords and (
                (isinstance(node.func, ast.Name) and node.func.id == "str")
                or _resolve(node.func, self.aliases) == "os.fspath"):
            node = node.args[0]
        return node

    def depth(self, node) -> int | None:
        node = self._unwrap(node) if node is not None else None
        if node is None:
            return None
        if isinstance(node, ast.Name):
            return self._name(node)
        if isinstance(node, ast.Attribute):
            if node.attr == "parent":
                inner = self.depth(node.value)
                return inner - 1 if inner is not None and inner >= 1 else None
            return None
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            left = self.depth(node.left)
            if left is None:
                return None
            right = self.depth(node.right)
            if right is not None:
                return right                 # an absolute tmp path on the right replaces the left
            extra, ok = self.operand(node.right)
            return left + extra if ok else None
        if isinstance(node, ast.Call):
            return self._call_depth(node)
        return None

    def _call_depth(self, node) -> int | None:
        fn = node.func
        full = _resolve(fn, self.aliases) if isinstance(fn, (ast.Name, ast.Attribute)) else None
        if full in ("pathlib.Path", "pathlib.PurePath", "pathlib.PurePosixPath",
                    "pathlib.PureWindowsPath") and node.args and not node.keywords:
            return self._join(self.depth(node.args[0]), node.args[1:])
        if full and full.startswith(LOCAL_TOPS) and any(
                self.depth(n) is not None for a in (*node.args, *(k.value for k in node.keywords))
                for n in ast.walk(a) if isinstance(n, (ast.Name, ast.Call, ast.BinOp))):
            return 1          # a path the module under test builds from a tmp_path argument
        if isinstance(fn, ast.Name) and len(self.funcs.get(fn.id, ())) == 1                 and fn.id not in self.ret_busy:
            func = self.funcs[fn.id][0]
            rets = [n.value for n in ast.walk(func) if isinstance(n, ast.Return)
                    and n.value is not None and self.scope(n) is func]
            self.ret_busy.add(fn.id)
            try:
                outs = [self.depth(r) for r in rets]
            finally:
                self.ret_busy.discard(fn.id)
            return None if not outs or None in outs else min(outs)
        if not isinstance(fn, ast.Attribute):
            return None
        if fn.attr == "mktemp" and isinstance(fn.value, ast.Name) \
                and fn.value.id == "tmp_path_factory":
            return 0
        base = self.depth(fn.value)
        if base is None or node.keywords:
            return None
        if fn.attr == "joinpath":
            return self._join(base, node.args)
        if fn.attr in ("resolve", "absolute") and not node.args:
            return base
        if fn.attr in ("with_name", "with_suffix") and len(node.args) == 1 and base >= 1:
            text = _const_str(node.args[0])
            if text is None or "/" in text or "\\" in text or ".." in text:
                return None
            if fn.attr == "with_suffix" and text and not text.startswith("."):
                return None
            return base
        return None

    def _join(self, base, args) -> int | None:
        if base is None:
            return None
        for arg in args:
            inner = self.depth(arg)
            if inner is not None:
                base = max(inner, 0)
                continue
            extra, ok = self.operand(arg)
            if not ok:
                return None
            base += extra
        return base

    def own_source(self, node) -> bool:
        """`Path(__file__)` / `Path(mod.__file__)`: the module's own source may be read."""
        node = self._unwrap(node) if node is not None else None
        if isinstance(node, ast.Call) and _resolve(node.func, self.aliases) == "pathlib.Path" \
                and len(node.args) == 1:
            arg = node.args[0]
            return (isinstance(arg, ast.Name) and arg.id == "__file__") or (
                isinstance(arg, ast.Attribute) and arg.attr == "__file__")
        return False
