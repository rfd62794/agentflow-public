"""The "dependencies" hold's one exception, split out of merge_ready.py.

merge_ready.hold_reason holds any PR touching a dependency file
(pyproject.toml/uv.lock/requirements*.txt/package*.json) for Robert - except
when the diff provably only registers a new ``packages/*`` workspace member,
or a live directive's own text names every dependency the diff adds or
changes. This module is that exception's whole analysis: the dep-file diff
line shapes, the workspace-member registration grammar, the changed-name
extractor, the directive-vouch check, and the queue-state reader the default
seams wire in as ``directive_status``.

It was extracted verbatim from merge_ready.py (the 600-line architecture
ratchet, docs/architecture/violations-baseline.txt) - merge_ready keeps the
public hold_reason/assess_pr/sweep surface and imports the two entry points
it calls (_dependency_hold_is_lifted, _directive_state).
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

from directive_queue_mcp import (queue_block as dq_queue_block,
                                 scanner as dq_scanner,
                                 worktree as dq_worktree)

# --- the one exception to the "dependencies" hold ----------------------------
# Line shapes a pyproject.toml/uv.lock diff writes when it only registers a new
# packages/* workspace member: the [tool.uv.workspace] member path string, the
# `x = { workspace = true }` source spec, and the member's own uv.lock entry
# (`source = { editable|virtual = "packages/x" }`, with dep references written
# `{ name = "x", editable = "packages/x" }`). Anything unrecognized holds - a
# false hold costs a morning glance, a false merge costs trust.
_WS_SPEC_RE = re.compile(r'^[\w.-]+\s*=\s*\{\s*workspace\s*=\s*true\s*\}\s*,?\s*$')
_WS_SPEC_NAME_RE = re.compile(r'^([\w.-]+)\s*=\s*\{\s*workspace\s*=\s*true\s*\}\s*,?\s*$')
_WS_PATH_RE = re.compile(r'^"packages/[^"]*"\s*,?$')
_WS_SOURCE_RE = re.compile(r'^source\s*=\s*\{\s*(?:editable|virtual)\s*=\s*"packages/[^"]*"\s*\}\s*,?\s*$')
_SECTION_RE = re.compile(r'^\[\[?[^\]]+\]?\]\s*$')
_FIELD_RE = re.compile(
    r'^(?:name|version|description|requires-python|readme|license)\s*=\s*"[^"]*"\s*,?\s*$')
_ARRAY_OPEN_RE = re.compile(r'^[\w.-]+\s*=\s*\[\s*$')
_ARRAY_CLOSE_RE = re.compile(r'^\]\s*,?\s*$')
_INLINE_ARRAY_RE = re.compile(r'^[\w.-]+\s*=\s*\[[^\[\]]*\]\s*,?\s*$')
_LOCK_ENTRY_RE = re.compile(r'^\{[^}]*\bname\s*=\s*"[^"]+"[^}]*\}\s*,?\s*$')
_LOCK_BARE_RE = re.compile(r'^\{\s*name\s*=\s*"([^"]+)"\s*\}\s*,?\s*$')
_ENTRY_NAME_RE = re.compile(r'\bname\s*=\s*"([^"]+)"')
_NAME_FIELD_RE = re.compile(r'^name\s*=\s*"([^"]+)"\s*,?\s*$')
_SPEC_FIELD_RE = re.compile(r'^([\w.-]+)\s*=\s*"[^"]*[<>=!~][^"]*"\s*,?\s*$')
_TABLE_FIELD_RE = re.compile(r'^([\w.-]+)\s*=\s*\{[^}]*\}\s*,?\s*$')
_QUOTED_RE = re.compile(r'^"([^"]+)"\s*,?\s*$')
_BARE_REQ_RE = re.compile(r'^([A-Za-z0-9_.-]+)(?:\[[^\]]*\])?\s*(?:===|~=|==|>=|<=|!=|<|>|;|$)')
# Keys whose LHS name is never the dependency being changed (structural fields
# and metadata), so `_changed_dependency_names` never reports them.
_STRUCTURAL_KEYS = frozenset({
    "source", "dependencies", "requires", "requires-dist", "requires-python",
    "members", "package", "name", "version", "description", "readme", "license",
    "authors", "maintainers", "keywords", "classifiers", "homepage", "repository",
    "build-backend", "testpaths", "sdist", "wheels", "markers", "overrides",
    "constraint-dependencies", "optional-dependencies", "dependency-groups",
    "dev", "extras", "tool",
})


def _dep_diff_lines(diff: str, dep_files: set[str]):
    """The added/removed content lines of the dep-file sections of `diff`:
    (added, removed, complete) - complete=False when a held dep file is
    deleted or absent; a partial diff proves nothing. `--- `/`+++ ` are
    file headers only outside a hunk (before `@@ `), never content inside it."""
    added, removed, seen = [], [], set()
    current, a_path, in_hunk = None, None, False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            m = re.match(r"diff --git a/(\S+) b/(\S+)$", line)
            a_path, current, in_hunk = (m.group(1), None, False) if m else (None, None, False)
        elif not in_hunk and line.startswith("--- "):
            current = None
        elif not in_hunk and line.startswith("+++ "):
            target = line[4:].strip()
            if target == "/dev/null" and a_path in dep_files:
                return [], [], False                 # a dep file was deleted
            current = None if target == "/dev/null" else \
                (target[2:] if target.startswith("b/") else target)
            if current in dep_files:
                seen.add(current)
        elif line.startswith("@@ "):
            in_hunk = True
        elif current is not None and current in dep_files:
            if line.startswith("+"):
                added.append(line[1:].strip())
            elif line.startswith("-"):
                removed.append(line[1:].strip())
    return added, removed, seen == dep_files


def _requirement_name(value: str) -> str:
    """The bare package name of a requirement string: "requests[security]>=2" ->
    "requests"."""
    m = re.match(r"[A-Za-z0-9_.-]+", value.strip())
    return m.group(0) if m else ""


def _workspace_names_proven(lines) -> set:
    """Package names these lines prove are packages/* workspace members: the LHS
    of an `x = { workspace = true }` spec, or the `name` of a lockfile dep entry
    carrying `editable`/`virtual = "packages/..."`."""
    proven = set()
    for line in lines:
        m = _WS_SPEC_NAME_RE.match(line)
        if m:
            proven.add(m.group(1))
        m = _ENTRY_NAME_RE.search(line)
        if m and ("editable" in line or "virtual" in line) and '"packages/' in line:
            proven.add(m.group(1))
    return proven


def _is_member_registration_line(line: str, proven: set) -> bool:
    """Is this added dep-file line provably part of registering a packages/*
    member - and nothing else?"""
    if not line.strip():
        return True
    if (_SECTION_RE.match(line) or _WS_SPEC_RE.match(line) or _WS_PATH_RE.match(line)
            or _WS_SOURCE_RE.match(line) or _FIELD_RE.match(line)
            or _ARRAY_OPEN_RE.match(line) or _ARRAY_CLOSE_RE.match(line)):
        return True
    if _LOCK_ENTRY_RE.match(line):                     # { name = "x", ... }
        if '"packages/' in line and ("editable" in line or "virtual" in line):
            return True
        bare = _LOCK_BARE_RE.match(line)
        return bool(bare) and bare.group(1) in proven
    m = _QUOTED_RE.match(line)                         # "x", inside a deps array
    if m:
        v = m.group(1)
        return v.startswith("packages/") or _requirement_name(v) in proven
    if _INLINE_ARRAY_RE.match(line):                   # x = ["a", "b>=1"]
        return all(v.startswith("packages/") or _requirement_name(v) in proven
                   for v in re.findall(r'"([^"]*)"', line))
    m = _SPEC_FIELD_RE.match(line) or _TABLE_FIELD_RE.match(line)   # x = ">=1" / x = {...}
    if m:
        return m.group(1) in proven
    return False


def _adds_only_workspace_members(added, removed) -> bool:
    """Every changed dep-file line provably registers a new packages/* member:
    pure additions only, at least one workspace-proving line, and every added
    line matching a member-registration shape."""
    if removed or not added:
        return False
    proven = _workspace_names_proven(added)
    has_proof = any(_WS_SPEC_RE.match(line) or _WS_PATH_RE.match(line)
                    or _WS_SOURCE_RE.match(line) for line in added)
    return has_proof and all(_is_member_registration_line(line, proven)
                             for line in added)


def _changed_dependency_names(lines) -> set:
    """The package names dep-file lines add or remove - what a vouching
    directive's own text must name, one name per added/changed dependency."""
    names = set()
    for line in lines:
        if _LOCK_ENTRY_RE.match(line):
            names.add(_ENTRY_NAME_RE.search(line).group(1))
            continue
        m = _NAME_FIELD_RE.match(line)
        if m:
            names.add(m.group(1))
            continue
        m = _TABLE_FIELD_RE.match(line) or _SPEC_FIELD_RE.match(line)
        if m and m.group(1) not in _STRUCTURAL_KEYS:
            names.add(m.group(1))
            continue
        if _INLINE_ARRAY_RE.match(line):
            names.update(_requirement_name(v) for v in re.findall(r'"([^"]*)"', line)
                         if not v.startswith("packages/"))
            continue
        m = _QUOTED_RE.match(line)
        if m and not m.group(1).startswith("packages/"):
            names.add(_requirement_name(m.group(1)))
            continue
        m = _BARE_REQ_RE.match(line)                    # requirements.txt shape
        if m:
            names.add(m.group(1))
    return names


def _directive_vouches(added, removed, branch: str, directive_status) -> bool:
    """Does a live directive's own text name every dependency the diff adds or
    changes? `directive_status` is a seam - callable(branch) -> the directive's
    queue state (status + text) or None - so this stays pure and tests never
    touch a real queue file. A Draft/Done/missing directive vouches nothing."""
    if not branch.startswith("directive/") or directive_status is None:
        return False
    try:
        state = directive_status(branch)
    except Exception:
        return False                                   # a broken seam vouches nothing
    if getattr(state, "status", None) not in ("Approved", "In progress", "Review"):
        return False
    names = (_changed_dependency_names(added + removed)
             - _workspace_names_proven(added + removed))
    text = getattr(state, "text", "") or ""
    return bool(names) and all(name in text for name in names)


def _dependency_hold_is_lifted(dep_files: set, *, branch: str, diff: str,
                               directive_status) -> bool:
    added, removed, complete = _dep_diff_lines(diff, dep_files)
    if not complete:
        return False
    if _adds_only_workspace_members(added, removed):
        return True
    return _directive_vouches(added, removed, branch, directive_status)


def _directive_state(repo_root, branch):
    """The queue status and file text of the directive a directive/* branch
    serves - read from this checkout's docs/directives (queue status lives on
    the main checkout; the PR diff is never the source). None when the branch
    names no directive file here."""
    if not branch.startswith("directive/"):
        return None
    directives = Path(repo_root) / "docs" / "directives"
    if not directives.is_dir():
        return None
    for path in sorted(directives.rglob("*.md")):
        if dq_worktree.branch_name(
                repo_root.name, dq_scanner.queue_name(path)) != branch:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        state = dq_queue_block.parse(text)
        return SimpleNamespace(status=(state.status if state else "") or "",
                               text=text,
                               change_class=(state.change_class if state else None))
    return None
