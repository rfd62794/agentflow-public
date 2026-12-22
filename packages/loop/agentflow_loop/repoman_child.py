"""RepoMan child context (RepoMan_Child_Context_Directive, 2026-10-12): the one
shared answer to "where do this child's files live and how is it verified"
that every RepoMan child directive (brief, gates, doctor) builds on.

`resolve_context(workspace, "RFDGameStudio/shoal")` splits the address with
children.resolve, reads the repo's docs/children.json through children.load,
and reports the child's docs dir (docs_path when declared, else the code
path), the paths a directive may touch, its declared verify command, and which
of DIRECTION.md / ROADMAP.md exist on disk. Pure: the only I/O is
children.load and Path.is_file. AgentFlow knows only the file, the address
form and resolution - no game-specific logic (spec decision C6).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from agentflow_board import children


@dataclass(frozen=True)
class ChildContext:
    """What one `Repo/child` address resolves to."""
    repo: str                      # "RFDGameStudio"
    child: str                     # "shoal"
    docs_dir: str                  # repo-relative posix, children.path_for(...) as written
    scope_paths: tuple[str, ...]   # posix, no trailing slash: (child.path,) plus docs_path when set and different
    verify_cmd: str | None         # Child.verify
    direction_path: str | None     # "<docs_dir>/DIRECTION.md" if that file exists under the repo, else None
    roadmap_path: str | None       # same for ROADMAP.md


def _posix(path: str) -> str:
    """A declared repo-relative path, normalised: backslashes to '/', no
    trailing slash."""
    return path.replace("\\", "/").rstrip("/")


def _existing(repo_root: Path, rel: str) -> str | None:
    """`rel` when that file exists under repo_root, else None - a missing
    DIRECTION.md/ROADMAP.md is information, never an error."""
    return rel if (repo_root / rel).is_file() else None


def resolve_context(workspace, address: str) -> ChildContext | None:
    """`Repo` -> None: a bare repo names no child. `Repo/child` -> the child's
    ChildContext; children.resolve() raises ValueError for a malformed
    address and that propagates. A repo with no children.json, or an id not
    in it, raises KeyError with the known ids in the message so a CLI can
    print them. `workspace` holds the repos: Path(workspace) / repo is the
    repo root."""
    repo, child_id = children.resolve(address)
    if child_id is None:
        return None
    repo_root = Path(workspace) / repo
    known = children.load(repo_root)
    child = next((c for c in known if c.id == child_id), None)
    if child is None:
        ids = ", ".join(c.id for c in known) or "none"
        raise KeyError(f"unknown child {child_id!r} for {repo}; known: {ids}")
    docs_dir = _posix(child.docs_path or child.path)
    scope = [_posix(child.path)]
    if child.docs_path is not None:
        docs = _posix(child.docs_path)
        if docs != scope[0]:
            scope.append(docs)
    return ChildContext(
        repo=repo,
        child=child_id,
        docs_dir=docs_dir,
        scope_paths=tuple(scope),
        verify_cmd=child.verify,
        direction_path=_existing(repo_root, f"{docs_dir}/DIRECTION.md"),
        roadmap_path=_existing(repo_root, f"{docs_dir}/ROADMAP.md"),
    )
