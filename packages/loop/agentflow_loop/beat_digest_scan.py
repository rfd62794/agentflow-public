"""The beat digest's workspace repo scan + slug pass (split out of
beat_digest.py): every checkout under the workspace, its slug, and the
findings for entries skipped for cause (unreadable folder, unregistered
scratch clone, unusable repo index). A known repo with no slug is never
skipped - it stays a failed slug, so prs/pushes read `unknown` and retry."""

from __future__ import annotations

import os
from pathlib import Path


def scan_repos(settings, pooled, slug_of, hidden, no_remote: str) -> dict:
    """``{"remoteless": [names], "findings": [lines], "rows": [{name, path,
    slug}]}``. `pooled(rows, fn, phase)` runs the per-repo slug reads under the
    digest's budget; `slug_of(path)` is its memoized reader; `hidden(name,
    protected, registered)` is its protected/temp-clone filter."""
    from agentflow_loop import pulse
    from directive_queue_mcp import scanner
    # Absolute, so every row path is too: a checkout whose name starts with
    # `-` (e.g. `sample_project`) must never reach git or gh as a
    # bare relative argument that could be read as an option.
    workspace = Path(os.path.abspath(settings.workspace))
    registered, index_problem = scanner.registered_repo_index(workspace)
    findings: list[str] = []
    if index_problem:
        # fail open (nothing counts as unregistered) - and say so
        findings.append(f"Agents/REPOS.md: {scanner.REASON_INDEX} ({index_problem})")
    rows = []
    for c in sorted(workspace.iterdir()):
        if hidden(c.name, settings.protected or (), registered):
            continue
        try:
            if not (c / ".git").exists():
                continue
        except OSError as exc:
            # one unreadable folder is a finding, not a dead digest
            findings.append(f"{c.name}: unreadable ({type(exc).__name__})")
            continue
        rows.append({"name": c.name, "path": c})

    def slug_or_bare(row):
        got = slug_of(row["path"])
        if got:
            return got
        # a fresh `git init` has no remote at all: nothing on GitHub to
        # vanish from. Only a clean empty `git remote` counts - a failed
        # read stays a failed slug.
        code, text = pulse._git(row["path"], "remote")
        return no_remote if code == 0 and not text.strip() else None

    slugs = pooled(rows, slug_or_bare, "repos")

    def unregistered(row) -> bool:
        """No slug AND positive proof it is a scratch clone of a sibling: a
        usable index that does not list it, and every remote (read OK) is a
        local path into another checkout of this workspace. A failed or empty
        remote read, an indexed name, an unusable index, or ANY network/outside
        remote is never proof (those stay unknown)."""
        if index_problem or slugs.get(row["name"])                 or row["name"].casefold() in registered:
            return False
        code, text = pulse._git(row["path"], "remote", "-v")
        urls = {ln.split()[1] for ln in text.splitlines()
                if len(ln.split()) >= 2} if code == 0 else set()
        return scanner.is_clone_of_workspace_sibling(urls, row["path"], workspace)

    skipped = {r["name"] for r in rows
               if r["name"] in slugs and slugs[r["name"]] is None
               and unregistered(r)}
    findings += [f"{n}: {scanner.REASON_UNREGISTERED}" for n in sorted(skipped)]
    return {"remoteless": [r["name"] for r in rows if slugs.get(r["name"]) == no_remote],
            "findings": findings,
            "rows": [dict(r, slug=slugs.get(r["name"])) for r in rows
                     if slugs.get(r["name"]) != no_remote and r["name"] not in skipped]}
