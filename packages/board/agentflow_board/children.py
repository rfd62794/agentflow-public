"""docs/children.json: a repo declares its child projects; the swarm addresses
them as `Repo/child-id`.

A child is a project inside a repo - RFDGameStudio's demos are the first case -
with its own direction, roadmap and declared working area, while the parent
repo stays the unit of git (spec: docs/superpowers/specs/2026-09-22-child-projects-design.md).
The file is written by the repo's own tooling and committed, in either of two
shapes: a bare list of {id, path, label} entries, or an object
{"version": n, "children": [...]} wrapping that list. The optional `docs_path`
points at the folder holding a child's DIRECTION.md/ROADMAP.md when those live
away from its code folder, and the optional `verify` is the child's declared
verify command. A repo with no children.json has no children and nothing
changes for it.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Child:
    id: str
    path: str                            # the child's primary (code) folder
    label: str
    docs_path: str | None = None         # where its DIRECTION.md/ROADMAP.md live
    verify: str | None = None            # the child's declared verify command


def _to_child(item: object) -> Child | None:
    """One entry or None when its shape is off. The contract is {id, path,
    label} plus optional `docs_path` and `verify`; id and path are the
    identity, so an entry without both is malformed, as is a
    present-but-wrong-typed field."""
    if not isinstance(item, dict):
        return None
    cid, path = item.get("id"), item.get("path")
    label, docs_path = item.get("label"), item.get("docs_path")
    verify = item.get("verify")
    if not isinstance(cid, str) or not cid:
        return None
    if not isinstance(path, str) or not path:
        return None
    if label is not None and not isinstance(label, str):
        return None
    if docs_path is not None and not isinstance(docs_path, str):
        return None
    if verify is not None and not isinstance(verify, str):
        return None
    return Child(id=cid, path=path, label=label or "",
                 docs_path=docs_path or None, verify=verify or None)


def load(repo_root) -> tuple[Child, ...]:
    """<repo_root>/docs/children.json parsed, sorted by id for deterministic
    order. Two shapes are accepted: a bare list of entries, or an object
    {"version": n, "children": [...]} as some repos' tooling writes it.
    Missing or malformed -> an empty tuple, never an exception: one bad
    file must not take the board down, the same fail-closed rule as
    direction/roadmap. A single malformed entry voids the whole file - a
    half-read index misroutes work, which is worse than none."""
    path = Path(repo_root) / "docs" / "children.json"
    if not path.is_file():
        return ()
    try:
        data = json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return ()
    if isinstance(data, dict):
        data = data.get("children")
    if not isinstance(data, list):
        return ()
    children = []
    for item in data:
        child = _to_child(item)
        if child is None:
            return ()
        children.append(child)
    return tuple(sorted(children, key=lambda c: c.id))


def resolve(address: str) -> tuple[str, str | None]:
    """`Repo` -> (repo, None); `Repo/child-id` -> (repo, child_id). Anything
    else - an empty side, a second slash - is a ValueError, never a silent
    misroute to the wrong child."""
    repo, slash, child = address.partition("/")
    if "/" in child:
        raise ValueError(f"address has too many segments: {address!r}")
    if not repo or (slash and not child):
        raise ValueError(f"not a `Repo` or `Repo/child-id` address: {address!r}")
    return repo, child or None


def path_for(repo_root, child_id: str) -> Path:
    """The repo-relative root for one child: `docs_path` when it declares one
    (so RFDGameStudio's docs/demos/<id>/ files are found), else `path`.
    The path is returned as written - callers join it to repo_root and it is
    never required to exist on disk. Unknown child_id -> KeyError."""
    for child in load(repo_root):
        if child.id == child_id:
            return Path(child.docs_path or child.path)
    raise KeyError(child_id)
