"""Fork-safe PR resolution for `agentflow merge`: which GitHub fork a PR
number actually lives on.

The old gate picked ONE slug, canonical first, and took whatever PR had the
number there - the 2026-11-09 wrong-repo incident on the Agents checkout
(origin = mirror copy, upstream = canonical fork). Resolution asks EVERY GitHub
remote: one slug has it -> use it (canonical or not); several with the same
head branch+sha -> mirrored PR, canonical wins; different heads -> refuse
(ambiguous fork); any lookup failure is a defer, never "absent". A remote
counts as GitHub only when its URL provably reaches github.com
(merge_remote_url.slug_from_url).
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from agentflow_loop.merge_remote_url import slug_from_url

FIELDS = "number,title,headRefName,headRefOid,baseRefName,state,url"


@dataclass(frozen=True)
class RemoteRef:
    name: str
    slug: str          # "" marks a non-GitHub remote - host_note says why
    url: str
    host_note: str = ""
    names: tuple = ()                     # every remote name sharing this slug


@dataclass(frozen=True)
class Resolution:
    """resolve_pr's answer; `defer`/`error` exclude a resolved slug."""
    n: int
    slug: str = ""
    remote: str = ""
    remote_names: tuple = ()
    view: dict | None = None
    candidates: tuple = ()
    defer: str = ""
    error: str = ""


def github_remotes(repo_root, git, ssh_config_path=None) -> list[RemoteRef]:
    """The GitHub remotes on this checkout, de-duplicated by slug
    (case-insensitive; all remote names kept). Excluded remotes ride along
    with slug "" and a host_note - reportable, never usable."""
    code, out = git(repo_root, "remote", "-v")
    by_slug: dict[str, RemoteRef] = {}
    excluded: list[RemoteRef] = []
    for line in (out if code == 0 else "").splitlines():
        parts = line.split()
        if len(parts) < 3 or parts[-1] != "(fetch)":
            continue
        slug, note = slug_from_url(parts[1], ssh_config_path)
        if slug is None:
            excluded.append(RemoteRef(parts[0], "", parts[1], note, (parts[0],)))
            continue
        prev = by_slug.get(slug.lower())
        names = (parts[0],) if prev is None else prev.names + \
            (() if parts[0] in prev.names else (parts[0],))
        by_slug[slug.lower()] = RemoteRef(
            (parts[0] if prev is None else prev.name), slug,
            (parts[1] if prev is None else prev.url),
            (note if prev is None else prev.host_note), names)
    return list(by_slug.values()) + excluded


def _status(gh, slug: str, n: int):
    """(status, view): 'found' | 'absent' | 'failed' - a repo gh cannot
    reach is 'failed', never 'absent'."""
    raw = gh("pr", "view", str(n), "--repo", slug, "--json", FIELDS)
    view = None
    if raw:
        try:
            view = json.loads(raw)
        except ValueError:
            view = None
    if isinstance(view, dict) and view:
        return ("found", view) if str(view.get("state") or "OPEN").upper() == "OPEN" \
            else ("absent", None)
    return ("absent", None) if gh("api", f"repos/{slug}") else ("failed", None)


def resolve_pr(n: int, remotes, gh, *, expect_head=None, only_remote=None,
               canonical=None) -> Resolution:
    """The fork PR `n` actually lives on - see the module docstring.
    `expect_head` (>= 7 chars) pins one candidate by sha prefix;
    `only_remote` restricts the lookup to that remote's slug; `canonical`
    is this checkout's canonical remote NAME, preferred on a mirror."""
    refs = [r for r in remotes if r.slug]
    if only_remote:
        refs = [r for r in refs if only_remote in r.names]
        if not refs:
            return Resolution(n, error=f"no github remote named {only_remote!r}")
    found, failed = [], []
    for ref in refs:
        status, view = _status(gh, ref.slug, n)
        if status == "found":
            found.append((ref, view))
        elif status == "failed":
            failed.append(ref.slug)
    cands = tuple({"slug": r.slug, "title": str(v.get("title") or ""),
                   "head": str(v.get("headRefOid") or ""),
                   "branch": str(v.get("headRefName") or ""),
                   "remotes": r.names} for r, v in found)
    if failed:
        return Resolution(n, candidates=cands,
                          defer="lookup failed: " + ", ".join(failed))
    if not found:
        return Resolution(n, error=f"no open PR #{n} on any github remote")
    by_head: dict = {}                    # same head branch+sha = the PR mirrored
    for rv in found:
        by_head.setdefault(
            (rv[1].get("headRefName"), rv[1].get("headRefOid")), []).append(rv)
    groups = list(by_head.values())
    if expect_head:
        groups = [g for g in groups
                  if str(g[0][1].get("headRefOid") or "").startswith(expect_head)]
        if not groups:
            return Resolution(n, candidates=cands,
                              error=f"no candidate head matches {expect_head}")
    if len(groups) > 1:
        return Resolution(n, candidates=cands, defer="ambiguous fork")
    ref, view = next((rv for rv in groups[0] if rv[0].name == canonical),
                     groups[0][0])
    return Resolution(n, slug=ref.slug, remote=ref.name,
                      remote_names=ref.names, view=view, candidates=cands)
