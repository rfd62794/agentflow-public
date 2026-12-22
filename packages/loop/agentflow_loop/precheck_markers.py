"""A directive's review markers (`<!-- check: -->`, `outputs`, `scope`, `aider`,
`emptied-ok`), read outside fenced code blocks.

Moved out of precheck.py unchanged to keep that module under the 600-line
ratchet; precheck re-exports every name, so callers keep importing from there.
"""

from __future__ import annotations

import re

# Copied from devin_cli_mcp.verify (don't import devin): the same marker syntax
# the dispatch preflight already honours.
_CHECK_RE = re.compile(r"<!--\s*check:\s*(.+?)\s*-->", re.DOTALL)
_OUTPUTS_RE = re.compile(r"<!--\s*outputs?:\s*(.+?)\s*-->", re.DOTALL)
_SCOPE_RE = re.compile(r"<!--\s*scope:\s*(.+?)\s*-->", re.DOTALL)
_FENCE = re.compile(r"^\s*```")
_AIDER_RE = re.compile(r"<!--\s*aider:\s*(.+?)\s*-->", re.DOTALL)
_AIDER_INELIGIBLE = {"no", "ineligible", "never"}
_EMPTIED_OK_RE = re.compile(r"<!--\s*emptied-ok:\s*(.+?)\s*-->", re.DOTALL)


def _outside_fences(text: str) -> str:
    """`text` with every fenced code block's interior blanked (lines replaced with an
    empty string, fence markers kept as-is) so a marker regex never matches an example
    shown inside a fence, matching free_run.scope_files's fence-tracking."""
    out, in_fence = [], False
    for line in (text or "").splitlines(keepends=True):
        if _FENCE.match(line):
            in_fence = not in_fence
            out.append(line)
            continue
        out.append("" if in_fence else line)
    return "".join(out)


def check_command(directive_text: str) -> str | None:
    match = _CHECK_RE.search(_outside_fences(directive_text))
    return match.group(1).strip() if match else None


def output_paths(directive_text: str) -> list[str]:
    """The paths a directive declares it will create (`<!-- outputs: a; b -->`)."""
    match = _OUTPUTS_RE.search(_outside_fences(directive_text))
    if not match:
        return []
    return [p.strip().replace("\\", "/") for p in re.split(r"[;,]", match.group(1)) if p.strip()]


def scope_paths(directive_text: str) -> list[str] | None:
    """The globs a `<!-- scope: a/**; b.py -->` marker declares - None when the
    directive declares no scope. Opt-in: an old directive with no marker is
    unaffected, exactly output_paths' own absent-marker behavior (except None,
    not [], is "absent" - a scope of zero globs must still mean "none declared")."""
    match = _SCOPE_RE.search(_outside_fences(directive_text))
    if not match:
        return None
    return [p.strip().replace("\\", "/") for p in re.split(r"[;,]", match.group(1)) if p.strip()]


def _scope_matcher(glob: str) -> re.Pattern:
    """One scope glob -> a regex over repo-relative paths: `*` and `?` never
    cross `/`, `**` crosses directories (`a/**` is everything under a/, and
    `a/**/b` matches a/b as well as a/x/b)."""
    segs = [s for s in glob.split("/") if s != ""]
    parts: list[str] = []
    for i, seg in enumerate(segs):
        if seg == "**":
            parts.append(r"(?:[^/]+/)*" if i < len(segs) - 1 else r".*")
            continue
        parts.append(
            "".join(r"[^/]*" if c == "*" else r"[^/]" if c == "?" else re.escape(c)
                    for c in seg)
            + ("/" if i < len(segs) - 1 else ""))
    return re.compile("^" + "".join(parts) + "$")


def _in_scope(path: str, globs: list[str]) -> bool:
    return any(_scope_matcher(g).match(path) for g in globs)


def aider_ineligible(directive_text: str) -> str | None:
    """The marker's stated reason when `<!-- aider: no|ineligible|never -->` (case-
    insensitive) is present outside any fence; None otherwise - absent, or any other
    value (e.g. "yes"), means eligible, unchanged from today's behavior."""
    match = _AIDER_RE.search(_outside_fences(directive_text))
    if not match:
        return None
    value = match.group(1).strip()
    return value if value.lower() in _AIDER_INELIGIBLE else None


def emptied_ok_paths(directive_text: str) -> set[str]:
    """The paths a directive declares emptied on purpose (`<!-- emptied-ok: p -->`);
    a declared path annotates instead of Blocking. Same rules as output_paths:
    outside fences only, `;`/`,`-separated."""
    return {p.strip().replace("\\", "/")
            for m in _EMPTIED_OK_RE.findall(_outside_fences(directive_text))
            for p in re.split(r"[;,]", m) if p.strip()}
