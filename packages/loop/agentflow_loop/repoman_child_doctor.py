"""RepoMan child doctor rows (RepoMan_Child_Doctor_Directive, 2026-10-12): a
master repo's docs/children.json is probed so the doctor can warn which
children still lack a DIRECTION.md or ROADMAP.md (collapsing past COLLAPSE_AT
so a big studio stays readable) and which direction folders under
DIRECTION_ROOTS have no children.json entry. Every failing row carries the
repoman-runbook: prefix, which doctor maps to warn - never a failure. Pure
reads only: children.load, resolve_context's Path.is_file probes and the
direction-folder listing.
"""

from __future__ import annotations

from pathlib import Path

from agentflow_board import children
from agentflow_loop import repoman_child

#: The one place a master's direction folders are declared: every immediate
#: subfolder of docs/demos/ that holds a DIRECTION.md is expected to be named
#: for a child in docs/children.json.
DIRECTION_ROOTS = ("docs/demos",)

#: Per-child missing-file rows collapse into one summary row past this count.
COLLAPSE_AT = 8


def _missing(ctx: repoman_child.ChildContext) -> str:
    """The orientation files absent from one resolved child, joined."""
    return ", ".join(name for name, found in
                     (("DIRECTION.md", ctx.direction_path),
                      ("ROADMAP.md", ctx.roadmap_path)) if found is None)


def _drift(repo_root: Path, known: set[str]) -> list[str]:
    """Each '<root>/<name>/DIRECTION.md' under DIRECTION_ROOTS whose <name> is
    no known child id, sorted for a stable report."""
    found = []
    for root in DIRECTION_ROOTS:
        base = repo_root / root
        if not base.is_dir():
            continue
        for folder in sorted(base.iterdir()):
            if folder.is_dir() and folder.name not in known \
                    and (folder / "DIRECTION.md").is_file():
                found.append(f"{root}/{folder.name}/DIRECTION.md")
    return found


def child_checks(workspace, repos) -> list[tuple[bool, str]]:
    """repoman-runbook rows for each granted repo's children: one warn row per
    child missing DIRECTION.md and/or ROADMAP.md (a single collapsed row past
    COLLAPSE_AT), one warn row per direction folder missing from
    docs/children.json, and one ok row for a clean master. A repo with no
    readable children.json adds no rows at all."""
    out: list[tuple[bool, str]] = []
    for repo in repos:
        repo_root = Path(workspace) / repo
        known = children.load(repo_root)
        if not known:
            continue
        before = len(out)
        lacking = []
        for child in known:
            ctx = repoman_child.resolve_context(workspace, f"{repo}/{child.id}")
            names = _missing(ctx)
            if names:
                lacking.append((child.id, names))
        if len(lacking) > COLLAPSE_AT:
            first = ", ".join(cid for cid, _ in lacking[:5])
            out.append((False, f"repoman-runbook: {repo}: {len(lacking)} of "
                               f"{len(known)} children lack DIRECTION.md/"
                               f"ROADMAP.md (first: {first})"))
        else:
            out += [(False, f"repoman-runbook: {repo}/{cid} lacks {names}")
                    for cid, names in lacking]
        out += [(False, f"repoman-runbook: {repo}: {rel} has no entry in "
                        "docs/children.json")
                for rel in _drift(repo_root, {c.id for c in known})]
        if len(out) == before:
            out.append((True, f"repoman-runbook: {repo} children all have "
                              "DIRECTION.md and ROADMAP.md"))
    return out
