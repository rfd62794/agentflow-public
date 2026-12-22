"""Scratch-clone detection for workspace repo discovery (split out of scanner.py).

The workspace index (``Agents/REPOS.md``) is the positive evidence a folder is
a real, known repo; a checkout is judged an unregistered scratch clone only on
positive proof (see ``unregistered_checkout``), and an unusable index fails
open. ``summarize_findings`` renders the operator line the digest and doctor
share. Pure filesystem reads - no git spawn, no MCP.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from pathlib import Path

# A row of Agents/REPOS.md: "| `Name` | what it is |". Backticks/bold around the
# name are optional, a cell may list several names ("`A` / `B`") or trail a
# note ("`Name` (note)"); header ("Repo") and separator ("---") rows are dropped.
_INDEX_CELL = re.compile(r"^\|([^|]*)\|")
_BACKTICKED = re.compile(r"`([^`]+)`")
_INDEX_NOT_NAMES = frozenset({"repo", "repository", "name", "project"})

# Findings are "<name>: <reason>"; the reasons below are fixed strings so the
# digest, doctor and discovery all dedupe and summarise the same lines.
REASON_UNREGISTERED = "unregistered checkout"
REASON_INDEX = "index unusable"
WORKSPACE_NAME = "<workspace>"


def registered_repo_index(workspace_root: Path) -> tuple[frozenset[str], str | None]:
    """``(names, problem)`` from the workspace index (``Agents/REPOS.md``).
    ``names`` are the case-folded folder names it lists - positive evidence a
    folder is a real, known repo. ``problem`` is None for a usable index, else
    why it is not (``missing``, ``unreadable (PermissionError)``, ``no repo
    rows``). An unusable index is NOT evidence that nothing is registered:
    callers must fail open (skip nothing on the "unregistered" rule)."""
    path = workspace_root / "Agents" / "REPOS.md"
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except FileNotFoundError:
        return frozenset(), "missing"
    except OSError as exc:
        return frozenset(), f"unreadable ({type(exc).__name__})"
    names = set()
    for line in text.splitlines():
        m = _INDEX_CELL.match(line.strip())
        if not m:
            continue
        cell = m.group(1)
        found = _BACKTICKED.findall(cell)
        if not found:                       # bare or **bold** name, maybe trailing text
            bare = cell.replace("*", " ").split()
            found = bare[:1]
        for name in found:
            name = name.strip()
            if name.casefold() not in _INDEX_NOT_NAMES and name and not set(name) <= set("-: "):
                names.add(name.casefold())
    return frozenset(names), (None if names else "no repo rows")


def registered_repo_names(workspace_root: Path) -> frozenset[str]:
    """The case-folded names the index lists; empty when it is unusable (see
    registered_repo_index for the problem, and fail open on it)."""
    return registered_repo_index(workspace_root)[0]


def git_remote_urls(path: Path) -> list[str] | None:
    """Every ``url =`` under a ``[remote ...]`` section of ``path/.git/config``,
    read as plain text (no git spawn). None when that cannot be read as a
    plain config (a ``.git`` file, an unreadable config): unknown, never a
    reason to skip."""
    try:
        text = (path / ".git" / "config").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    urls, in_remote = [], False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            in_remote = stripped.lower().startswith("[remote ")
        elif in_remote and stripped.lower().startswith("url"):
            key, _, value = stripped.partition("=")
            if key.strip().lower() == "url" and value.strip():
                urls.append(value.strip())
    return urls


def _local_path_of(url: str, base: Path) -> str | None:
    """The normalised local folder a remote URL names, or None when it is not
    a local path (a network address, or a UNC share - which is never touched,
    since resolving one opens an SMB connection). Relative paths resolve
    against ``base`` (the clone itself)."""
    u = url.strip()
    if u.lower().startswith("file:"):
        u = u[5:].lstrip("/") if re.match(r"^file:/+[A-Za-z]:", u, re.I) else u[5:]
        u = re.sub(r"^//+", "/", u)
    if u.startswith(("\\\\", "//")):
        return None
    m = re.match(r"^/([A-Za-z])/(.*)$", u)                  # MSYS /c/GitHub/x
    if m:
        u = f"{m.group(1)}:/{m.group(2)}"
    if not (re.match(r"^[A-Za-z]:[\\/]", u) or u.startswith(("/", "\\", "./", "../", ".\\", "..\\"))):
        return None
    if u.startswith(("./", "../", ".\\", "..\\")):
        u = str(base / u)
    # A Windows-style path recorded in a config read on POSIX: normpath leaves
    # "\\" as a filename character there, so fold it to "/" first. (UNC was
    # already refused above; on Windows normpath does this itself.)
    return os.path.normcase(os.path.normpath(u.replace("\\", "/")))


def is_clone_of_workspace_sibling(urls: Iterable[str], path: Path, workspace_root: Path) -> bool:
    """True when ``urls`` is non-empty and EVERY remote is a local folder INSIDE
    ``workspace_root`` that is another git checkout there - what a scratch
    ``git clone <sibling repo>`` leaves as its ``origin``. A remote anywhere
    else (a bare mirror elsewhere, a UNC share, any network address) is not
    this proof, so the repo is kept."""
    urls = list(urls)
    if not urls:
        return False
    root = os.path.normcase(os.path.normpath(str(workspace_root)))
    me = os.path.normcase(os.path.normpath(str(path)))
    for url in urls:
        target = _local_path_of(url, path)
        if target is None or not target.startswith(root + os.sep):
            return False
        sibling = target[len(root) + 1:].split(os.sep, 1)[0]
        sibling_path = os.path.join(root, sibling)
        if not sibling or sibling_path == me:
            return False
        try:
            if not os.path.exists(os.path.join(sibling_path, ".git")):
                return False
        except OSError:
            return False
    return True


def unregistered_checkout(p: Path, registered: Iterable[str], workspace_root: Path,
                           index_ok: bool = True) -> bool:
    """True for a checkout that is clearly a scratch clone of a sibling repo:
    the index is usable and does not list it, AND it has remotes, AND every
    one is a local path into another checkout in this workspace. An unusable
    index, no remote (a fresh ``git init``), any other remote, a ``.git``
    file or an unreadable config all keep the repo - the rule only ever fires
    on positive evidence, so a real repo is never skipped by it. (A
    docs/directives keep-rule was considered and rejected: a clone carries its
    source's directives, so it would defeat the rule.)"""
    if not index_ok or p.name.casefold() in registered:
        return False
    return is_clone_of_workspace_sibling(git_remote_urls(p) or [], p, workspace_root)


def summarize_findings(findings: Iterable[str]) -> str:
    """One operator line from ``"<name>: <reason>"`` findings, e.g. ``scan:
    skipped 1 unregistered checkout: x; 1 unreadable: y``. Empty string for
    none."""
    unreg, unread, other = [], [], []
    for f in sorted(set(findings)):
        name, _, reason = f.partition(": ")
        if name == "Agents/REPOS.md":
            detail = reason[len(REASON_INDEX):].strip() if reason.startswith(REASON_INDEX) else ""
            other.append(f"repo index unusable {detail}".strip())
        elif reason.startswith(REASON_UNREGISTERED):
            unreg.append(name)
        elif reason.startswith("unreadable"):
            unread.append(name)
        else:
            other.append(f)
    parts = []
    if unreg:
        parts.append(f"skipped {len(unreg)} unregistered checkout{'s' if len(unreg) != 1 else ''}: "
                     + ", ".join(unreg[:3]) + (", ..." if len(unreg) > 3 else ""))
    if unread:
        parts.append(f"{len(unread)} unreadable: " + ", ".join(unread[:3])
                     + (", ..." if len(unread) > 3 else ""))
    parts += other
    return "scan: " + "; ".join(parts) if parts else ""


