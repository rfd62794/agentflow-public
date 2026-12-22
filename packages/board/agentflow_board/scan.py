"""What is actually on disk and on GitHub: per-project git health, stray folders, remote repos.

Ported from Portfolio/pulse.py (check, evaluate, untracked_folders, github_repos). Changes:
several GitHub owners, archived status kept, and stray folders split into git repos (which
the board may add as untriaged) and plain folders (which only ever become a proposal).
"""

from __future__ import annotations

import fnmatch
import inspect
import json
import os
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from agentflow_board.model import Board, Project

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


@dataclass
class Health:
    """Git state of one project checkout, as read by check().

    exists is False when the path has no .git. dirty counts `git status --porcelain` lines,
    ahead/behind come from `@{u}...HEAD` (None when there is no upstream), local_only counts
    commits on any branch that no remote ref contains, stashes counts stash entries, and
    last_commit is HEAD's committer date in UTC.
    """
    exists: bool = False
    branch: str = ""
    dirty: int = 0
    ahead: int | None = None
    behind: int | None = None
    local_only: int = 0  # commits on any branch that no remote has
    stashes: int = 0
    last_commit: datetime | None = None

    @property
    def days(self) -> int | None:
        """Whole days since last_commit, or None when there is no last commit."""
        if not self.last_commit:
            return None
        return (datetime.now(timezone.utc) - self.last_commit).days


@dataclass
class Row:
    """A project as the status page shows it: the board entry plus what the scan found."""
    project: Project
    health: Health | None = None
    flags: list[tuple[str, str]] = field(default_factory=list)  # (severity, text)
    children: list[dict] = field(default_factory=list)   # [{id, label, next, questions}]

    def __getattr__(self, name):          # name, tier, next, what, waiting read through
        return getattr(self.project, name)


@dataclass
class RemoteRepo:
    """A GitHub repository: its owner/name and whether it is archived."""
    name_with_owner: str
    archived: bool = False


@dataclass
class ScanResult:
    """What one scan() found: project rows, stray folders, unlisted remote repos, github_ok."""
    rows: list[Row]
    stray_repos: list[Path]            # git repos under scan_roots that no project lists
    stray_folders: list[Path]          # non-git folders under scan_roots that no project lists
    remote_unlisted: list[RemoteRepo]  # repos under github_owners that no project lists
    remote: dict[str, RemoteRepo]      # every remote repo seen, by lowercased owner/name
    github_ok: bool                    # False when a listing failed (gh missing or logged out)


def git(path: Path, *args: str) -> str | None:
    """Run `git -C path args`; return stripped stdout, or None on a nonzero exit code."""
    r = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, encoding="utf-8",
                       errors="replace", stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    return r.stdout.strip() if r.returncode == 0 else None


def check(path: Path, fetch: bool) -> Health:
    """Read a checkout's Health. Returns an empty Health when path has no .git.

    When fetch is True, runs `git fetch -q --all` first.
    """
    h = Health()
    if not (path / ".git").exists():
        return h
    h.exists = True
    if fetch:
        git(path, "fetch", "-q", "--all")
    h.branch = git(path, "branch", "--show-current") or "(detached)"
    h.dirty = len((git(path, "status", "--porcelain") or "").splitlines())
    counts = git(path, "rev-list", "--left-right", "--count", "@{u}...HEAD")
    if counts:
        h.behind, h.ahead = (int(x) for x in counts.split())
    h.local_only = len((git(path, "log", "--branches", "--not", "--remotes", "--oneline") or "").splitlines())
    h.stashes = len((git(path, "stash", "list") or "").splitlines())
    last = git(path, "log", "-1", "--format=%cI")
    if last:
        h.last_commit = datetime.fromisoformat(last).astimezone(timezone.utc)
    return h


def evaluate(row: Row, stale_days: int) -> None:
    """Append (severity, text) flags to row.flags in place, based on row.health.

    Tiers parked, done, external and untriaged get "info" instead of "warn" for git issues.
    An active row untouched for more than stale_days gets a "warn" flag.
    """
    p, h = row.project, row.health
    if p.path and h and not h.exists:
        row.flags.append(("crit", f"folder missing: {p.path}"))
        return
    if not h or not h.exists:
        return
    minor = p.tier in ("parked", "done", "external", "untriaged")
    if h.dirty:
        row.flags.append(("info" if minor else "warn", f"{h.dirty} uncommitted file{'s' * (h.dirty != 1)}"))
    if h.ahead:
        row.flags.append(("info" if minor else "warn", f"{h.ahead} commit{'s' * (h.ahead != 1)} not pushed"))
    if h.behind:
        row.flags.append(("info" if minor else "warn", f"{h.behind} commit{'s' * (h.behind != 1)} behind upstream"))
    if h.ahead is None:
        row.flags.append(("info", f"branch {h.branch} has no upstream"))
    if h.local_only and h.local_only != (h.ahead or 0):
        row.flags.append(("info", f"{h.local_only} local-only commits across branches"))
    if h.stashes:
        row.flags.append(("info", f"{h.stashes} stash{'es' * (h.stashes != 1)}"))
    if p.tier == "active" and h.days is not None and h.days > stale_days:
        row.flags.append(("warn", f"active but untouched for {h.days} days - still a focus?"))
    if p.tier == "archived":
        row.flags.append(("info", "archived on GitHub; local clone can go to cold storage"))


def github_repos(owner: str) -> list[RemoteRepo] | None:
    """List up to 400 repos for owner via `gh repo list`.

    Returns None when gh cannot run, times out, exits nonzero, or its output does not parse.
    """
    try:
        r = subprocess.run(
            ["gh", "repo", "list", owner, "--limit", "400", "--json", "nameWithOwner,isArchived"],
            capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    try:
        return [RemoteRepo(x["nameWithOwner"], bool(x.get("isArchived"))) for x in json.loads(r.stdout)]
    except (ValueError, KeyError, TypeError):
        return None


# Scratch-dir shapes the harness mkdtemp's beside workspace checkouts.
# Sibling of directive_queue_mcp/scanner.py::is_scratch (the canonical copy —
# duplicated here because agentflow_board must not depend on the queue
# package). Covers every tempfile.mkdtemp(prefix=...) in packages/ plus the
# verify-*/agentflow-inbox-*/_/. shapes the 2026-10-10 audit named.
_SCRATCH_PREFIXES = (
    "agentflow-eval-",
    "agentflow-eval-review-",
    "agentflow-eval-run-",
    "agentflow-ids-",
    "agentflow-inbox-",
    "agentflow-lint-dispatch-",
    "agentflow-signprobe-",
    "agentflow-verify-",
    "agentflow-verify-tmp-",
    "devin-acp-probe-",
    "dq-inbox-",
    "rfd-merge-",
    "verify-",
    "_",
    ".",
)


def _is_scratch(name: str) -> bool:
    """True when a folder name is harness scratch, not a real project."""
    return name.lower().startswith(_SCRATCH_PREFIXES)


def _is_ignored(name: str, ignored: set[str]) -> bool:
    """Exact match, or an fnmatch glob (`*`/`?`) entry in ignore_folders."""
    if name in ignored:
        return True
    return any(("*" in pat or "?" in pat) and fnmatch.fnmatch(name, pat)
               for pat in ignored)


def stray_paths(board: Board, projects: list[Project]) -> tuple[list[Path], list[Path]]:
    """Folders under scan_roots that no project lists: (git repos, plain folders)."""
    known = {Path(p.path).resolve() for p in projects if p.path}
    ignored = set(board.setting("ignore_folders") or {})
    repos, plain = [], []
    for root in board.setting("scan_roots") or []:
        root = Path(root)
        if not root.is_dir():
            continue
        for d in sorted(root.iterdir()):
            if not d.is_dir() or d.resolve() in known:
                continue
            if _is_scratch(d.name) or _is_ignored(d.name, ignored):
                continue
            (repos if (d / ".git").exists() else plain).append(d)
    return repos, plain


def _child_roadmap(path: Path, c):
    """The child's roadmap: M6.2's `roadmap.load(root, child_id)` when the
    installed signature offers it, the child's own ROADMAP.md parsed the same
    way otherwise. None on any failure - a bad child doc must not break a scan."""
    try:
        from agentflow_board import roadmap
        if "child_id" in inspect.signature(roadmap.load).parameters:
            try:
                return roadmap.load(path, c.id)
            except TypeError:
                pass
        rm_path = path / str(c.docs_path or c.path) / "ROADMAP.md"
        if not rm_path.is_file():
            return None
        text = roadmap._read(rm_path)
        if text is None:
            return None
        data, errors = roadmap._load_block(text)
        return roadmap._to_roadmap(data, rm_path, errors)
    except Exception:                                    # noqa: BLE001
        return None


def project_children(path: Path) -> list[dict]:
    """[{id, label, next, questions}] for the children a repo declares in
    docs/children.json - [] when the file or the `children` module (M6.1) is
    absent. Each child's next step and open questions come from its own
    ROADMAP.md."""
    try:
        from agentflow_board import children, roadmap
    except ImportError:
        return []
    try:
        kids = children.load(path)
    except Exception:                                    # noqa: BLE001
        return []
    out = []
    for c in kids:
        entry = {"id": c.id, "label": c.label or c.id, "next": "", "questions": 0}
        rm = _child_roadmap(path, c)
        if rm is not None:
            nxt = roadmap.next_steps(rm)
            entry["next"] = (nxt[0].title or nxt[0].id) if nxt else ""
            entry["questions"] = len(roadmap.open_questions(rm))
        out.append(entry)
    return out


def scan(board: Board, *, fetch: bool = False, offline: bool = False, list_repos=github_repos) -> ScanResult:
    """Scan the board's projects, stray folders and GitHub owners into a ScanResult.

    fetch is passed to check() for each project. offline skips listing GitHub repos.
    list_repos(owner) gives each owner's repos; None from it sets github_ok to False.
    """
    projects = board.projects()
    stale_days = int(board.setting("stale_days", 14) or 14)
    rows = []
    for p in projects:
        row = Row(p, check(Path(p.path), fetch) if p.path else None)
        evaluate(row, stale_days)
        if p.path:
            row.children = project_children(Path(p.path))
        rows.append(row)

    stray_repos, stray_folders = stray_paths(board, projects)

    remote: dict[str, RemoteRepo] = {}
    github_ok = True
    if not offline:
        for owner in board.github_owners():
            listed = list_repos(owner)
            if listed is None:
                github_ok = False
                continue
            remote.update({r.name_with_owner.lower(): r for r in listed})
    known = {p.repo.lower() for p in projects if p.repo}
    ignored = {str(k).lower() for k in (board.setting("ignore_folders") or {})}
    unlisted = [r for key, r in sorted(remote.items())
                if key not in known and key.split("/")[-1] not in ignored and not r.archived]
    return ScanResult(rows, stray_repos, stray_folders, unlisted, remote, github_ok)
