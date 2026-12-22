"""The eval contract check (split out of eval_tasks.py at the 600-line ratchet).

SWE-bench's fairness rule: a task only probes capability when the observable
contract is in the text the run sees. `test.patch` is hidden, so any name or
exact string it pins that `directive.md` never specified is grading on an
unstated interface - a "contract gap". The check is deterministic text
analysis: the exercised surface is (what the tests import/call/assert) ANDed
with (what reference.patch's public surface adds), so pre-existing helpers
like `queue_block.render` never count. eval_tasks.py re-exports every name
here, so `eval_tasks.<name>` callers and tests are unchanged.
"""

from __future__ import annotations

import ast
import difflib
import re
import textwrap
from dataclasses import dataclass, field
from pathlib import PurePosixPath

CONTRACT_MIN_LITERAL = 24          # asserted strings this long pin an output format

_FROM_RE = re.compile(r"^\s*from\s+([A-Za-z_][\w.]*)\s+import\s+(.*)")
_IMPORT_RE = re.compile(r"^\s*import\s+([\w.,\s]+?)\s*(?:#.*)?$")
_CALL_RE = re.compile(r"\b([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)\s*\(")
_DEF_RE = re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z_]\w*)\s*\(")
_CLASS_RE = re.compile(r"^\s*class\s+([A-Za-z_]\w*)")
_CONTRACT_SECTION_RE = re.compile(r"(?ms)^## Contract\n.*?(?=^## |\Z)")


@dataclass
class ContractReport:
    """The exercised contract and the part of it the directive text pins."""
    modules: list[str]                     # imported modules the change created
    functions: list[str]                   # called public names the change adds
    literals: list[str]                    # asserted strings > CONTRACT_MIN_LITERAL
    missing_modules: list[str] = field(default_factory=list)
    missing_functions: list[str] = field(default_factory=list)
    missing_literals: list[str] = field(default_factory=list)

    @property
    def gap(self) -> bool:
        return bool(self.missing_modules or self.missing_functions
                    or self.missing_literals)


def _patch_files(patch_text: str) -> dict[str, dict]:
    """Per path in a unified diff: the added line texts and whether the file is new."""
    files: dict[str, dict] = {}
    cur, old_null = None, False
    for ln in patch_text.splitlines():
        if ln.startswith("diff --git"):
            cur, old_null = None, False
        elif ln.startswith("--- "):
            old_null = ln[4:].strip() == "/dev/null"
        elif ln.startswith("+++ "):
            p = ln[4:].strip()
            p = p[2:] if p.startswith("b/") else p
            cur = None if p == "/dev/null" else files.setdefault(
                p, {"lines": [], "new": old_null})
        elif cur is not None and ln.startswith("+"):
            cur["lines"].append(ln[1:])
    return files


def _bind(out: dict, module: str, name: str) -> None:
    src, _, alias = name.partition(" as ")
    bound = (alias or src).strip()
    if bound:
        out[bound] = (module, src.strip())


def _imports(lines: list[str]) -> dict[str, tuple[str, str | None]]:
    """{bound name: (module, imported name|None)} from added lines - so a call like
    `qb.render(` resolves to `directive_queue_mcp.queue_block.render`. Parenthesised
    multi-line from-imports accumulate until the `)`."""
    out: dict[str, tuple[str, str | None]] = {}
    collecting, pending = None, []
    for ln in lines:
        s = ln.strip()
        if collecting is not None:
            part, sep, _ = s.partition(")")
            pending += part.split(",")
            if sep:
                for n in pending:
                    _bind(out, collecting, n)
                collecting, pending = None, []
            continue
        m = _FROM_RE.match(ln)
        if m:
            tail = m.group(2).strip()
            if tail.startswith("(") and ")" not in tail:
                collecting, pending = m.group(1), []
                continue
            for n in tail.strip("()").split(","):
                _bind(out, m.group(1), n)
            continue
        m = _IMPORT_RE.match(ln)
        if m:
            for n in m.group(1).split(","):
                n = n.strip()
                if not n:
                    continue
                src, _, alias = n.partition(" as ")
                src = src.strip()
                if alias.strip():
                    out[alias.strip()] = (src, None)
                else:
                    top = src.split(".")[0]
                    out[top] = (top, None)
    return out


def _resolve(call: str, imports: dict) -> str:
    """A dotted call like `scorecard.cards` -> its import-qualified path
    `agentflow_budget.scorecard.cards`; unbound names pass through."""
    head, _, rest = call.partition(".")
    mod, attr = imports.get(head, (None, None))
    if mod is None:
        return call
    base = f"{mod}.{attr}" if attr else mod
    return f"{base}.{rest}" if rest else base


def _str_consts(nodes) -> list[str]:
    out = []
    for node in nodes:
        for n in ast.walk(node):
            if isinstance(n, ast.Constant) and isinstance(n.value, str):
                out.append(n.value)
    return out


def _assert_literals(lines: list[str]) -> list[str]:
    """String constants inside assert statements, longer than CONTRACT_MIN_LITERAL.
    A whole new test file parses as one blob; a fragmentary hunk falls back to
    accumulating each `assert` until it parses on its own."""
    try:
        tree = ast.parse("\n".join(lines))
        return [s for s in _str_consts(
            n for n in ast.walk(tree) if isinstance(n, ast.Assert))
                if len(s) > CONTRACT_MIN_LITERAL]
    except SyntaxError:
        pass
    out, buf = [], ""
    for ln in lines:
        if not buf and not re.match(r"\s*assert\b", ln):
            continue
        buf = f"{buf}\n{ln}" if buf else ln
        try:
            tree = ast.parse(textwrap.dedent(buf))
        except SyntaxError:
            if buf.count("\n") >= 20:
                buf = ""
            continue
        out += _str_consts(n for n in ast.walk(tree) if isinstance(n, ast.Assert))
        buf = ""
    return [s for s in out if len(s) > CONTRACT_MIN_LITERAL]


def _module_of(path: str) -> str:
    """`packages/budget/agentflow_budget/scorecard.py` -> `agentflow_budget.scorecard`."""
    parts = list(PurePosixPath(path).parts)
    if parts and parts[-1].endswith(".py"):
        parts[-1] = parts[-1][:-3]
    if len(parts) > 2 and parts[0] == "packages":
        parts = parts[2:]
    elif len(parts) > 1 and parts[0] == "src":
        parts = parts[1:]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _surface(patch_text: str) -> tuple[dict[str, dict[str, str]], set[str]]:
    """({module: {public name: def line}}, {new-file modules}) from a patch's added
    `def`/`class` lines - the merged change's public surface."""
    defs: dict[str, dict[str, str]] = {}
    new_modules: set[str] = set()
    for path, info in _patch_files(patch_text).items():
        if not path.endswith(".py"):
            continue
        mod = _module_of(path)
        if info["new"]:
            new_modules.add(mod)
        bucket = defs.setdefault(mod, {})
        for ln in info["lines"]:
            m = _DEF_RE.match(ln) or _CLASS_RE.match(ln)
            if m and not m.group(1).startswith("_"):
                bucket[m.group(1)] = ln.strip()
    return defs, new_modules


def _named(name: str, text: str) -> bool:
    """Is a dotted module/function path pinned by the directive text? A bare prose
    mention is not a pin: the leaf must appear in code form (backticked, called
    `f(`, in a dotted path `a.f`, or as `f.py`), or a dotted suffix like
    `spend.types_text` must appear outright."""
    parts = name.split(".")
    for i in range(len(parts) - 1):
        cand = ".".join(parts[i:])
        if re.search(rf"(?<![\w]){re.escape(cand)}(?![\w])", text):
            return True
    leaf = parts[-1]
    return bool(re.search(
        rf"`{re.escape(leaf)}|{re.escape(leaf)}\s*\(|"
        rf"(?<![\w])[\w]+(?:\.[\w]+)*\.{re.escape(leaf)}(?![\w])|"
        rf"(?<![\w]){re.escape(leaf)}\.[\w]|"
        rf"(?<![\w]){re.escape(leaf)}\.py\b", text))


def _literal_pinned(lit: str, text: str) -> bool:
    """An asserted string is pinned when the directive carries a contiguous run of
    its digit-masked skeleton (the format, not the example's numbers)."""
    def skel(s: str) -> str:
        return re.sub(r"\d+(?:\.\d+)?", "N", " ".join(s.split()))
    a, b = skel(lit), skel(text)
    return difflib.SequenceMatcher(
        None, a, b, autojunk=False).find_longest_match().size >= CONTRACT_MIN_LITERAL


def contract_gap(test_patch: str, directive: str, reference: str) -> ContractReport:
    """What the hidden tests exercise that the merged change introduced, scored
    against what the directive text pins. Modules/functions count only when they
    resolve into reference.patch's public surface."""
    defs, new_modules = _surface(reference)
    imports: dict[str, tuple[str, str | None]] = {}
    literals: list[str] = []
    modules, functions = set(), set()
    for info in _patch_files(test_patch).values():
        lines = info["lines"]
        fmap = _imports(lines)
        imports.update(fmap)
        literals += _assert_literals(lines)
        for ln in lines:
            for m in _CALL_RE.finditer(ln):
                target = _resolve(m.group(1), fmap)
                mod, _, leaf = target.rpartition(".")
                if mod in defs and leaf in defs[mod]:
                    functions.add(target)
    for bound, (mod, attr) in imports.items():
        dotted = f"{mod}.{attr}" if attr else mod
        if mod in new_modules:
            modules.add(mod)
        if dotted in new_modules:
            modules.add(dotted)
        if attr and mod in defs and attr in defs[mod]:
            functions.add(dotted)
    return ContractReport(
        modules=sorted(modules), functions=sorted(functions), literals=literals,
        missing_modules=[m for m in sorted(modules) if not _named(m, directive)],
        missing_functions=[f for f in sorted(functions) if not _named(f, directive)],
        missing_literals=[s for s in literals if not _literal_pinned(s, directive)])


def _sig(defline: str) -> str:
    """`def cards(runs: list[dict], *, since=None) -> dict:` -> `cards(runs, *, since)` -
    the shape the tests pin, without annotations or defaults."""
    line = defline.strip().rstrip(":")
    m = re.match(r"(?:async\s+)?def\s+(\w+)\s*\(", line)
    if not m:
        c = re.match(r"class\s+(\w+)", line)
        return c.group(1) if c else line
    name, rest, depth, end = m.group(1), line[m.end():], 1, None
    for i, ch in enumerate(rest):
        depth += (ch == "(") - (ch == ")")
        if depth == 0:
            end = i
            break
    if end is None:
        return f"{name}(...)"
    params = []
    for p in _split_params(rest[:end]):
        p = p.strip()
        if not p:
            continue
        if p in ("*", "/"):
            params.append(p)
            continue
        mm = re.match(r"\*{0,2}\w+", p)
        params.append(mm.group(0) if mm else p)
    return f"{name}({', '.join(params)})"


def _split_params(params: str) -> list[str]:
    out, depth, cur = [], 0, ""
    for ch in params:
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == "," and depth == 0:
            out.append(cur)
            cur = ""
        else:
            cur += ch
    out.append(cur)
    return out


def _mask_literal(lit: str, test_patch: str) -> str | None:
    """The asserted string paraphrased so the Contract section never quotes test
    text: digits become N, a leading `label:` becomes `<label>:`, and a skeleton
    that still appears verbatim loses its first word. None when nothing safe
    remains - the caller then falls back to a generic sentence."""
    skel = re.sub(r"\d+(?:\.\d+)?", "N", " ".join(lit.split())).strip()
    if re.match(r"[a-z_]+:", skel):
        skel = "<label>:" + skel.split(":", 1)[1]
    if skel and skel not in test_patch:
        return skel
    parts = skel.split(" ", 1)
    if len(parts) > 1:
        elided = "… " + parts[1]
        if elided not in test_patch:
            return elided
    return None


def contract_section(rep: ContractReport, defs: dict[str, dict[str, str]],
                     test_patch: str) -> str:
    """The `## Contract` block: a prose spec of the exercised surface. Module and
    function shapes come from reference.patch (the oracle, which a run may learn
    from the code it must write); asserted strings are masked, never quoted."""
    lines = ["## Contract", "",
             "The hidden grading tests exercise this interface:", ""]
    by_mod: dict[str, list[str]] = {}
    for f in rep.functions:
        mod, _, leaf = f.rpartition(".")
        by_mod.setdefault(mod, []).append(leaf)
    for m in rep.missing_modules:
        sigs = ", ".join(f"`{_sig(defs[m][n])}`" for n in by_mod.pop(m, [])
                         if n in defs.get(m, {}))
        lines.append(f"- implementation lives in `{m}`"
                     + (f"; it exposes {sigs}" if sigs else ""))
    extra: dict[str, list[str]] = {}
    for f in rep.missing_functions:
        mod, _, leaf = f.rpartition(".")
        if mod not in rep.missing_modules:
            extra.setdefault(mod, []).append(leaf)
    for mod, names in sorted(extra.items()):
        sigs = ", ".join(f"`{_sig(defs[mod][n])}`" for n in names if n in defs[mod])
        lines.append(f"- `{mod}` adds {sigs}")
    masked = [s for s in (_mask_literal(lit, test_patch)
                          for lit in rep.missing_literals) if s]
    if masked:
        lines.append("- output wording is pinned:")
        lines += [f"  - `{s}`" for s in masked]
    elif rep.missing_literals:
        lines.append("- the tests pin exact output strings on this interface")
    return "\n".join(lines) + "\n"
