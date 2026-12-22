"""Open PRs on the board's repos: the review lane for interactive work.

Interactive Devin poses work as a pushed branch plus `gh pr create`; this is what surfaces
it. At board-refresh time each `repo:` slug on the board is listed once and the result is
cached in `state_dir/open-prs.json`, which the site's "Waiting on you" panel reads. A PR
merged or closed on GitHub simply stops being listed - there are no bookkeeping verbs to
forget. Tests inject `list_prs` and `deletion_counts`, so nothing here needs gh.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from agentflow_board import deletion_guard

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

# `gh pr list` returns only the newest --limit PRs: a cap below the open count silently
# drops the oldest (they then read as "no longer open"). gh paginates internally, so
# this is just "all of them".
PR_LIST_LIMIT = 500


_REPOS_PATH = re.compile(r"(?:^|/)repos/([^/]+)/[^/?]+(?:[/?]|$)")


def _owner_from_repo_value(value: str) -> str | None:
    """`--repo`/`-R` take `[HOST/]OWNER/REPO` - the owner is always the
    second-to-last slash segment, host prefix or not."""
    parts = value.split("/")
    return parts[-2] if len(parts) >= 2 and parts[-2] else None


def _repo_owner(args: tuple[str, ...]) -> str | None:
    """The owner gh would resolve this call against, from whichever form
    the call actually uses: a `--repo`/`-R` flag (as `--repo value`,
    `--repo=value` or `-R value`), or - `_repo_tree`'s `gh api
    repos/<owner>/<repo>/...` calls take no --repo flag at all, the owner
    sits in the path itself - a bare `repos/<owner>/<repo>/...` argument
    (relative or a full URL)."""
    for i, a in enumerate(args):
        if a in ("--repo", "-R") and i + 1 < len(args):
            return _owner_from_repo_value(args[i + 1])
        if a.startswith("--repo="):
            return _owner_from_repo_value(a[len("--repo="):])
    for a in args:
        m = _REPOS_PATH.search(a)
        if m:
            return m.group(1)
    return None


def _gh_env(owner: str | None) -> dict[str, str] | None:
    """A per-owner `GH_TOKEN` override for a repo only the SECOND of two
    logged-in `gh` accounts can see - `gh`'s single global "active account"
    otherwise makes every call for that owner fail with "Could not resolve
    to a Repository" regardless of which account is active (2026-12-09:
    this is what broke both beat-digest's PR sweep and a real `agentflow
    merge`). `GH_TOKEN_<OWNER>` (owner upper-cased, non-alnum -> '_'), set
    as a user env var, opts a specific owner in; None (today's behavior,
    inherit the parent env as-is) when that owner has no override configured."""
    if not owner:
        return None
    token = os.environ.get("GH_TOKEN_" + re.sub(r"[^A-Za-z0-9]", "_", owner).upper())
    if not token:
        return None
    env = os.environ.copy()
    env["GH_TOKEN"] = token
    return env


def _gh(*args: str, timeout: float = 60.0) -> str | None:
    """One gh call: its stdout, or None when gh is missing, fails or times out.
    `timeout` bounds the call; a ctx-gated wrapper (the janitor pass's
    GatedSeam) clamps it to the gate's remaining seconds."""
    try:
        r = subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW,
                           timeout=timeout, env=_gh_env(_repo_owner(args)))
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 else None


def _list_prs(slug: str) -> str | None:
    return _gh("pr", "list", "--repo", slug, "--json",
               "number,title,url,headRefName,baseRefName,author,isDraft", "--limit",
               str(PR_LIST_LIMIT))


def _pr_diff(slug: str, number) -> str | None:
    return _gh("pr", "diff", str(number), "--repo", slug)


def _repo_tree(slug: str, ref: str) -> str | None:
    return _gh("api", f"repos/{slug}/git/trees/{ref}?recursive=1")


def _default_deletion_counts():
    """The deletion_counts seam: (base_files, deleted) per PR through gh, with each
    repo's base tree fetched once. None when a read fails - the count annotates a PR,
    it is never a reason to drop one."""
    trees: dict[tuple[str, str], int | None] = {}

    def counts(slug: str, number, base: str) -> tuple[int, int] | None:
        if not base or number is None:
            return None
        key = (slug, base)
        if key not in trees:
            trees[key] = deletion_guard.tree_size(_repo_tree(slug, base) or "")
        patch = _pr_diff(slug, number)
        if patch is None or trees[key] is None:
            return None
        return trees[key], deletion_guard.deleted_in_patch(patch)

    return counts


def collect(board, state_dir: Path, *, list_prs=None, deletion_counts=None, now=None) -> Path:
    """Refresh state/open-prs.json: open PRs on every repo: slug on the board."""
    list_prs = list_prs or _list_prs
    deletion_counts = deletion_counts or _default_deletion_counts()
    generated = (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")

    names = {}                                   # slug -> project name; first project wins
    for p in board.projects():
        if p.repo and p.repo not in names:
            names[p.repo] = p.name

    entries = []
    for slug, project in names.items():
        raw = list_prs(slug)
        if raw is None:                          # gh missing/failed: lose this repo, not the rest
            continue
        try:
            items = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(items, list):
            continue
        for it in items:
            if not isinstance(it, dict):
                continue
            author = it.get("author")
            login = author.get("login") if isinstance(author, dict) else None
            entry = {
                "project": project, "repo": slug,
                "number": it.get("number"), "title": it.get("title") or "",
                "url": it.get("url") or "", "branch": it.get("headRefName") or "",
                "author": login or "",
                "draft": bool(it.get("isDraft")),
            }
            counts = deletion_counts(slug, entry["number"], it.get("baseRefName") or "")
            if counts is not None:
                entry["deleted_files"] = counts[1]
                if deletion_guard.is_mass_deletion(*counts):
                    entry["deletion_note"] = deletion_guard.note(*counts)
            entries.append(entry)
    entries.sort(key=lambda e: (e["repo"].lower(), e["number"] or 0))

    path = Path(state_dir) / "open-prs.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"generated_at": generated, "prs": entries}, indent=1),
                   encoding="utf-8")
    os.replace(tmp, path)
    return path
