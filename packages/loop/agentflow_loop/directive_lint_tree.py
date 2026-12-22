"""Which tree a directive's cited paths are judged against (Lint_Cited_Path_Root).

The lint checks used to ask the live checkout's own refs — a possibly stale local
`main`, or whatever branch that checkout happens to sit on — so a path that exists
on the directive's own branch tree, or on the fetched `origin/<base>`, was flagged
missing. `resolve_token` answers "does <path> exist in the tree the directive is
judged against?", first hit wins:

1. the directive's own working tree when lint runs inside a worktree
   (`git rev-parse --show-toplevel` next to the directive file), checked on disk
   and then in that worktree's HEAD tree;
2. the git tree of the directive's base ref — `origin/<base>` first, a local
   `<base>` only when no remote ref resolves;
3. the live checkout's working tree, only when no ref resolves at all.

A `git ls-tree -r --name-only <ref>` runs once per (root, ref) per lint run and
each ref's resolvability is likewise cached — the module caches are cleared at
the start of `directive_lint.lint()`. Every git probe goes through the injected
`ctx.seams.git`; a git failure degrades to the next lookup step, never to an
exception.
"""

from __future__ import annotations

import re
from pathlib import Path

# The token/path helpers live in directive_lint_checks; imported lazily inside
# the functions that need them so this module can be imported in any order
# (directive_lint_checks itself imports names back out of directive_lint, so a
# top-level import here would deadlock the cycle).

_TREE_CACHE: dict[tuple[str, str], frozenset[str] | None] = {}
_REF_CACHE: dict[tuple[str, str], bool] = {}


def clear_tree_cache() -> None:
    """Drop the per-run tree listings and ref resolutions; lint() calls this
    once per run."""
    _TREE_CACHE.clear()
    _REF_CACHE.clear()


def _ref_resolves(git, root: Path, ref: str) -> bool:
    key = (str(Path(root)), ref)
    if key not in _REF_CACHE:
        try:
            code, out = git(root, "rev-parse", "--verify", "--quiet", ref)
        except Exception:                            # noqa: BLE001 - degrade, never raise
            code, out = -1, ""
        _REF_CACHE[key] = code == 0 and bool(out.strip())
    return _REF_CACHE[key]


def base_ref(git, root: Path, base: str | None) -> str | None:
    """The ref a directive's base is judged against: `origin/<base>` preferred —
    a stale local `<base>` must not beat the fetched remote — the local ref only
    when no remote ref resolves, None when neither does."""
    if not base:
        return None
    for cand in (f"origin/{base}", base):
        if _ref_resolves(git, root, cand):
            return cand
    return None


def _ls_tree(git, root: Path, ref: str) -> frozenset[str] | None:
    """Every name in `<ref>`'s tree under root — None when the listing fails.
    One subprocess per (root, ref) per run via _TREE_CACHE."""
    key = (str(Path(root)), ref)
    if key not in _TREE_CACHE:
        try:
            code, out = git(root, "ls-tree", "-r", "--name-only", ref)
        except Exception:                            # noqa: BLE001
            code, out = -1, ""
        _TREE_CACHE[key] = frozenset(out.split()) if code == 0 else None
    return _TREE_CACHE[key]


def _toplevel(git, path: Path) -> Path | None:
    """`git rev-parse --show-toplevel` next to the directive file — its own
    checkout/worktree, which need not be the live one."""
    try:
        code, out = git(Path(path).parent, "rev-parse", "--show-toplevel")
    except Exception:                                # noqa: BLE001
        return None
    first = out.strip().splitlines()[0] if out.strip() else ""
    return Path(first) if code == 0 and first else None


def _file_at(git, root: Path, ref: str, token: str) -> str | None:
    """token's content inside `ref`'s tree under root, or None."""
    try:
        code, out = git(root, "show", f"{ref}:{token}")
    except Exception:                                # noqa: BLE001
        return None
    return out if code == 0 else None


def _on_disk(root: Path, token: str) -> str | None:
    try:
        f = Path(root) / token
        return f.read_text(encoding="utf-8", errors="replace") if f.is_file() else None
    except OSError:
        return None


def resolve_token(git, *, token: str, path: Path, repo_root: Path,
                  base: str | None) -> str | None:
    """token's content from the first tree that has it (module docstring's
    order), or None when no tree carries it."""
    try:
        live = Path(repo_root).resolve()
    except OSError:
        live = Path(repo_root)
    # 1. the worktree the directive sits in — only when it isn't the live checkout
    top = _toplevel(git, path)
    if top is not None:
        try:
            same = top.resolve() == live
        except OSError:
            same = top == live
        if not same:
            content = _on_disk(top, token)
            if content is not None:
                return content
            content = _file_at(git, top, "HEAD", token)
            if content is not None:
                return content
    # 2. the directive's base ref. A ref that resolves but lacks the token means
    # the path is absent at the judged base, not a fallback to the live tree.
    ref = base_ref(git, repo_root, base)
    if ref is not None:
        tree = _ls_tree(git, repo_root, ref)
        if tree is not None and token in tree:
            return _file_at(git, repo_root, ref, token)
        return None
    # 3. the live checkout's working tree — only when no ref resolved at all
    return _on_disk(repo_root, token)


# `<!-- new: path/to/file.py -->` — an explicit "this directive creates it" tag.
_NEW_TAG_RE = re.compile(r"<!--\s*new:\s*([^\s>]+)")
# Doc-wide "declared new" wording: "New file", "new module", "new test", "(new)".
_NEW_WORDS_RE = re.compile(r"\bnew\s+(?:file|module|test)\b|\(new\)", re.IGNORECASE)
# A list item (or sentence start) opening with "New:" / "New " — only counts for
# paths the Scope section actually names.
_NEW_OPENER_RE = re.compile(r"^\s*(?:[-*+]\s*)?\**\s*new\b\s*:?", re.IGNORECASE)
# A lead-in line that opens a block of paths the directive creates: `Create:`,
# `New files:`, `Files to create:` or `New:` once markdown decoration — list
# markers, bold `*`, numbering — is stripped from the line.
_CREATE_LEAD_WORDS = frozenset({"create:", "newfiles:", "filestocreate:", "new:"})
_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s")
_HEADING_MARK_RE = re.compile(r"^#{1,6}\s")
_LEAD_STRIP_RE = re.compile(r"[\s*\-0-9.()]+")


def _block_line(row: tuple[int, str, bool]) -> bool:
    """True when a content line still belongs to a create-block: fenced content,
    a list item or an indented line — never a heading."""
    _n, line, in_fence = row
    if in_fence:
        return True
    if _HEADING_MARK_RE.match(line):
        return False
    return bool(_LIST_ITEM_RE.match(line) or line.startswith((" ", "\t")))


def _create_block_paths(text: str) -> set[str]:
    """Paths under a `Create:`/`New files:`/`Files to create:`/`New:` lead-in —
    every path in the following list items, indented lines or fenced block, up
    to the next blank line followed by a non-list line or the next heading."""
    from agentflow_loop.directive_lint_checks import _content_lines

    out: set[str] = set()
    rows = _content_lines(text)
    for i, (_n, line, in_fence) in enumerate(rows):
        if in_fence or _LEAD_STRIP_RE.sub("", line).lower() not in _CREATE_LEAD_WORDS:
            continue
        j = i + 1
        while j < len(rows):
            if rows[j][2]:                           # fenced block: block content
                out.update(_line_paths(rows[j][1]))
            elif not rows[j][1].strip():
                # A blank line ends the block only when non-list content or a
                # heading follows it; a list/indented/fenced line continues it.
                k = j + 1
                while k < len(rows) and not rows[k][1].strip():
                    k += 1
                if k >= len(rows) or not _block_line(rows[k]):
                    break
            elif _block_line(rows[j]):
                out.update(_line_paths(rows[j][1]))
            else:
                break
            j += 1
    return out


def _line_paths(line: str) -> list[str]:
    from agentflow_loop.directive_lint_checks import (
        _ABSOLUTE_RE, _PATH_EXTS, _PATH_TOKEN_RE)
    return [m.group(1).replace("\\", "/")
            for m in _PATH_TOKEN_RE.finditer(line)
            if not _ABSOLUTE_RE.match(m.group(1))
            and m.group(1).rsplit(".", 1)[-1].lower() in _PATH_EXTS]


def declared_new_paths(text: str) -> set[str]:
    """Paths the directive itself says it will create — a cited path it declares
    new is not flagged missing. The `<!-- new: -->` tag and a line saying "New
    file"/"new module"/"new test"/"(new)" count anywhere in the prose; a bare
    "New" list item counts only for paths the ## Scope section names (same
    section parser already_on_main uses — the two agree on what "the scope
    section" means); a `Create:`/`New files:`/`Files to create:`/`New:` lead-in
    declares every path in the list items, indented lines or fenced block that
    follow it."""
    from agentflow_loop.directive_lint_checks import _ABSOLUTE_RE, _content_lines

    out: set[str] = set()
    for m in _NEW_TAG_RE.finditer(text or ""):
        token = m.group(1).replace("\\", "/")
        if not _ABSOLUTE_RE.match(token):
            out.add(token)
    out.update(_create_block_paths(text or ""))
    try:
        from directive_queue_mcp import already_on_main
        scope_paths = set(already_on_main._scope_section_paths(text or ""))
    except Exception:                                # noqa: BLE001 - layering fail-open
        scope_paths = set()
    for _n, line, in_fence in _content_lines(text or ""):
        if in_fence:
            continue
        broad = _NEW_WORDS_RE.search(line)
        opener = _NEW_OPENER_RE.match(line)
        if not (broad or opener):
            continue
        for token in _line_paths(line):
            if broad or token in scope_paths:
                out.add(token)
    return out
