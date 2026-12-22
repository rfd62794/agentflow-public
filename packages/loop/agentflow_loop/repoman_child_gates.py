"""RepoMan child gates (RepoMan_Child_Gates_Directive, 2026-10-12): filename
and working-area checks on one child's directive batch.

The queue has no `Repo/child` repo value - a child's directives queue under
the master repo and carry the child only in the filename
(`<Child>_<Topic>_Directive.md`) and the paths the directive declares. So
these gates are filename + path checks only: `child-filename` pins the name
to the child, and the child-scope-* codes sort every path the directive
names - its ## Scope section plus ## Sandbox needs Read/Edit entries - into
own scope, a sibling child's folders (foreign, an error) or shared/master
territory (outside, a warning). Master-level directives simply run without
`--child`, which leaves this gate set off entirely.

Pure: no git, no filesystem. `ctx` is the caller-resolved ChildContext and
`others` the same repo's other children as (id, folders) pairs, both built
by the caller from agentflow_board.children.load.
"""

from __future__ import annotations

import re

# repoman_gates first: it imports directive_lint, which is the only safe way
# to reach directive_lint_checks (that module imports names back from
# directive_lint and cannot be the entry point of the import chain).
from agentflow_loop.repoman_gates import Gate
from agentflow_loop.directive_lint_checks import (
    _ABSOLUTE_RE, _PATH_EXTS, _PATH_TOKEN_RE)
from agentflow_loop.directive_lint_sandbox_checks import _needs_heading_line

_SECTION_HEAD_RE = re.compile(r"^#{2,6}\s+(.*?)\s*$")
_SECTION_END_RE = re.compile(r"^#{1,2}(?:\s|$)")
_NEEDS_ENTRY_RE = re.compile(r"\b(?:Read|Edit)\s*\(")


def _norm(path: str) -> str:
    """A repo-relative path the gate's way: '/' separators, no leading
    './', no trailing '/'."""
    return path.replace("\\", "/").removeprefix("./").rstrip("/")


def _inside(token: str, folder: str) -> bool:
    return token == folder or token.startswith(folder + "/")


def _tokens(line: str) -> list[str]:
    """Repo-relative path tokens on one line - the same extraction the
    lint's path citations use; absolute paths and non-source tokens never
    count."""
    out: list[str] = []
    for m in _PATH_TOKEN_RE.finditer(line):
        token = _norm(m.group(1))
        if _ABSOLUTE_RE.match(token):
            continue
        if token.rsplit(".", 1)[-1].lower() not in _PATH_EXTS:
            continue
        out.append(token)
    return out


def _scope_tokens(text: str) -> list[str]:
    """Path tokens declared anywhere in the `## Scope` section (numbered
    variants match - the convention carries a number)."""
    out, in_scope = [], False
    for line in (text or "").splitlines():
        if not in_scope:
            m = _SECTION_HEAD_RE.match(line)
            in_scope = bool(m and "scope" in m.group(1).lower())
            continue
        if _SECTION_END_RE.match(line):
            break
        out += _tokens(line)
    return out


def _needs_tokens(text: str) -> list[str]:
    """Path tokens in `## Sandbox needs` Read/Edit entries - the working
    area a directive declares outside its Scope prose."""
    head = _needs_heading_line(text or "")
    if head is None:
        return []
    out: list[str] = []
    for line in (text or "").splitlines()[head:]:
        if _SECTION_END_RE.match(line):
            break
        if _NEEDS_ENTRY_RE.search(line):
            out += _tokens(line)
    return out


def _filename_re(child_id: str) -> re.Pattern:
    """`<Slug>_` at the head of the name, case-insensitive with `-`/`_`
    equal and the id's own separators optional: `world_conquest` takes
    `World_Conquest_...` and `WorldConquest_...` alike."""
    slug = "[-_]?".join(re.escape(p) for p in re.split(r"[-_]", child_id))
    return re.compile(slug + r"[-_]", re.IGNORECASE)


def child_gates(ctx, others, name: str, text: str) -> list[Gate]:
    """The child gates for one batch file."""
    out: list[Gate] = []
    if not _filename_re(ctx.child).match(name):
        slug = "_".join(s.capitalize() for s in re.split(r"[-_]", ctx.child))
        out.append(Gate("child-filename", "error", name,
                        f"child {ctx.child} directives are named "
                        f"{slug}_<Topic>_Directive.md"))
    own = [_norm(p) for p in ctx.scope_paths]
    siblings = [(cid, [_norm(f) for f in folders]) for cid, folders in others]
    in_scope = False
    seen: set[str] = set()
    for token in _scope_tokens(text) + _needs_tokens(text):
        if any(_inside(token, folder) for folder in own):
            in_scope = True
            continue
        if token in seen:
            continue
        seen.add(token)
        foreign = next((cid for cid, folders in siblings
                        if any(_inside(token, f) for f in folders)), None)
        if foreign is not None:
            out.append(Gate("child-scope-foreign", "error", name,
                            f"`{token}` is inside child {foreign}'s folders - "
                            "cross-child changes are a separate directive "
                            "against the master"))
        else:
            out.append(Gate("child-scope-outside", "warn", name,
                            f"`{token}` is outside {ctx.child}'s scope and "
                            "every other child's - split it into a master "
                            "directive unless it is a read-only citation"))
    if not in_scope:
        out.append(Gate("child-scope-missing", "warn", name,
                        f"names no path inside {ctx.child}'s scope_paths "
                        f"({', '.join(ctx.scope_paths)})"))
    return out
