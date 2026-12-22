"""Git and PR facts for ONE repo, and the risk flags derived from them.

Local git only, as of the last fetch (never a fetch here). A hands-off repo gets the local
git state and nothing else: no PR lookup, no queue counts."""

from __future__ import annotations

from datetime import datetime

from .model import Flag, RepoEntry

DEFAULTS = {"stale_days": 30, "dirty_threshold": 10, "review_days": 14,
            "blocked_crit": 5, "pr_limit": 200}


def _parse_status(out: str) -> dict:
    """`git status --porcelain=v2 --branch`: branch, upstream, ahead/behind, dirty count."""
    info = {"branch": None, "upstream": None, "ahead": None, "behind": None, "dirty": 0}
    for line in out.splitlines():
        if line.startswith("# branch.head "):
            head = line[len("# branch.head "):].strip()
            info["branch"] = None if head == "(detached)" else head
        elif line.startswith("# branch.upstream "):
            info["upstream"] = line[len("# branch.upstream "):].strip()
        elif line.startswith("# branch.ab "):
            parts = line.split()
            try:
                info["ahead"], info["behind"] = int(parts[2].lstrip("+")), abs(int(parts[3]))
            except (IndexError, ValueError):
                pass
        elif line and not line.startswith("#"):
            info["dirty"] += 1
    return info


def _default_branch(git, repo) -> str | None:
    rc, out = git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if rc == 0 and "/" in out.strip():
        return out.strip().split("/", 1)[1]
    for name in ("main", "master"):
        if git(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{name}")[0] == 0:
            return name
    return None


def pr_slug(git, repo, remote: str = "origin") -> str | None:
    """owner/repo of the remote the PRs live on (origin by default - for team repos that is
    the fork even when a personal mirror is the canonical remote)."""
    from agentflow_loop import merge_remote_url
    rc, url = git(repo, "remote", "get-url", remote)
    if rc != 0 or not url.strip():
        rc, names = git(repo, "remote")
        first = names.split()[0] if rc == 0 and names.split() else None
        rc, url = git(repo, "remote", "get-url", first) if first else (1, "")
        if rc != 0:
            return None
    return merge_remote_url.slug_from_url(url.strip())[0]


def local_facts(entry: RepoEntry, repo, git, now: datetime) -> None:
    """Fill the local-git fields of `entry`; a git failure leaves them None."""
    rc, out = git(repo, "status", "--porcelain=v2", "--branch")
    if rc == 0:
        st = _parse_status(out)
        entry.branch, entry.upstream = st["branch"], st["upstream"]
        entry.ahead, entry.behind, entry.dirty = st["ahead"], st["behind"], st["dirty"]
    rc, out = git(repo, "log", "-1", "--format=%cI%x1f%s")
    if rc == 0 and "\x1f" in out:
        stamp, _, subject = out.strip().partition("\x1f")
        entry.last_commit_subject = subject.strip()
        try:
            when = datetime.fromisoformat(stamp)
            entry.last_commit_at = when.isoformat(timespec="minutes")
            entry.last_commit_days = max(0, (now - when).days)
        except ValueError:
            pass
    if not entry.base_branch:
        entry.base_branch = _default_branch(git, repo)
    if entry.upstream is None and entry.branch and entry.base_branch:
        rc, out = git(repo, "rev-list", "--count", f"origin/{entry.base_branch}..HEAD")
        if rc == 0 and out.strip().isdigit():
            entry.ahead_of_base = int(out.strip())


def pr_facts(entry: RepoEntry, repo, git, gh, limit: int, remote: str = "origin") -> list[str]:
    """Fill entry.prs from `gh pr list`; returns finding texts for a failed lookup."""
    import json
    slug = pr_slug(git, repo, remote)
    entry.pr_slug = slug
    if not slug:
        entry.prs_note = "no GitHub remote"
        return []
    out = gh("pr", "list", "--repo", slug, "--state", "open", "--json",
             "number,title,updatedAt,isDraft", "--limit", str(limit))
    try:
        data = json.loads(out) if out is not None else None
    except ValueError:
        data = None
    if not isinstance(data, list):
        entry.prs_note = "gh pr list failed"
        return [f"{entry.name}: gh pr list failed for {slug}"]
    entry.prs = [{"number": p.get("number"), "title": str(p.get("title") or ""),
                  "updated_at": p.get("updatedAt"), "draft": bool(p.get("isDraft"))}
                 for p in data if isinstance(p, dict)]
    if len(entry.prs) >= limit:
        entry.prs_note = f"first {limit} shown"
    return []


def derive_flags(entry: RepoEntry, cfg: dict) -> list[Flag]:
    flags: list[Flag] = []
    if entry.hands_off:
        flags.append(Flag("hands-off", "info", entry.hands_off_reason or "hands off"))
    if entry.prs and entry.last_commit_days is not None \
            and entry.last_commit_days >= cfg["stale_days"]:
        flags.append(Flag("stale-prs", "warn",
                          f"{len(entry.prs)} open PRs, last commit {entry.last_commit_days}d ago"))
    if entry.branch and entry.upstream is None:
        extra = f", {entry.ahead_of_base} not on origin/{entry.base_branch}" \
            if entry.ahead_of_base else ""
        flags.append(Flag("no-upstream", "warn", f"`{entry.branch}` has no upstream{extra}"))
    elif entry.branch is None and entry.dirty is not None:
        flags.append(Flag("detached-head", "info", "detached HEAD"))
    if entry.dirty is not None and entry.dirty >= cfg["dirty_threshold"]:
        flags.append(Flag("very-dirty", "warn", f"{entry.dirty} uncommitted paths"))
    q = entry.queue
    if q and q.blocked:
        sev = "crit" if len(q.blocked) >= cfg["blocked_crit"] else "warn"
        flags.append(Flag("blocked", sev, f"{len(q.blocked)} Blocked row{'s' * (len(q.blocked) != 1)}"))
    if q and q.old_review:
        flags.append(Flag("old-review", "warn",
                          f"{q.old_review} Review row{'s' * (q.old_review != 1)} "
                          f"older than {cfg['review_days']}d"))
    return flags
