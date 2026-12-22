"""The keep-fingerprint skip store for the `done_worktrees` janitor kind.

Split out of janitor_done_worktrees (size ratchet; behaviour unchanged): the
cheap (dir mtime, top-level count, HEAD) fingerprint, the skippable keep
reasons, and the on-disk skip cache. janitor_done_worktrees re-exports every
name here, so `jdw._fingerprint` / `jdw._skippable` / `jdw._gitdir_of` /
`jdw._repo_root_of` keep working. This module imports nothing from it (no
cycle) - `_gitdir_of` / `_repo_root_of` live here because the HEAD reader needs
them and the parent imports them back.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

_SKIPS_NAME = "done_worktrees_skips.json"


def _gitdir_of(gitfile: Path) -> Path | None:
    """The admin dir a linked worktree's `.git` FILE names (`gitdir: <abs>`),
    resolved to absolute; None when the file cannot be read or parsed."""
    try:
        text = gitfile.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        if line.strip().lower().startswith("gitdir:"):
            raw = line.split(":", 1)[1].strip()
            if not raw:
                return None
            p = Path(raw)
            return p if p.is_absolute() else (gitfile.parent / p)
    return None


def _repo_root_of(admin: Path) -> Path | None:
    """The checkout owning a `<repo>/.git/worktrees/<name>` admin dir."""
    try:
        if admin.parent.name == "worktrees" and admin.parent.parent.name == ".git":
            return admin.parent.parent.parent
    except (IndexError, OSError):
        pass
    return None

# --- the keep-fingerprint skip -------------------------------------------------------
#
# The measured cost driver (2026-11-23 evidence): every pass re-classified
# all ~346 folders at ~2 git calls each, and most rows come back `keep` the
# same way every time. A row whose last verdict was keep:dirty/unpushed and
# whose (dir mtime, top-level count, HEAD) fingerprint still holds is skipped
# for keep_skip_hours - reading the fingerprint is a stat, one scandir and two
# small file reads where a fresh classify pays two git subprocesses. Only
# `keep` outcomes ever skip: a stale keep delays a reap, it can never allow
# one - the TTL bounds the staleness a nested write or a push can hide.


_SKIPPABLE_KEEP = ("dirty", "detached HEAD - not pushed")


def _skippable(reason: str) -> bool:
    """The keep reasons a cached fingerprint may stand in for: dirty and
    unpushed/detached verdicts, which can only ever drift toward safer, never
    toward a wrong reap. Volatile keeps (in use, process table, young, row
    status) always re-classify."""
    return reason in _SKIPPABLE_KEEP or reason.startswith("unpushed (")


def _repo_gitdir(admin: Path) -> Path | None:
    """The common .git dir for a worktree admin dir: its `commondir` file
    when present, else <repo>/.git straight from the worktrees layout."""
    try:
        rel = (admin / "commondir").read_text(
            encoding="utf-8", errors="replace").strip()
    except OSError:
        rel = ""
    if rel:
        try:
            cand = Path(rel)
            cand = cand if cand.is_absolute() else (admin / cand).resolve()
            if cand.is_dir():
                return cand
        except OSError:
            pass
    root = _repo_root_of(admin)
    return (root / ".git") if root is not None else None


def _resolve_ref(admin: Path, ref: str) -> str | None:
    """`ref: refs/heads/x` -> its sha through loose refs then packed-refs -
    file reads only, never `git rev-parse` (a subprocess is exactly the cost
    the skip exists to avoid)."""
    repo_git = _repo_gitdir(admin)
    if repo_git is None:
        return None
    try:
        sha = (repo_git / ref).read_text(
            encoding="utf-8", errors="replace").strip()
        if sha:
            return sha
    except OSError:
        pass
    try:
        for line in (repo_git / "packed-refs").read_text(
                encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith(("#", "^")):
                continue
            sha, _, name = line.partition(" ")
            if name.strip() == ref:
                return sha.strip() or None
    except OSError:
        pass
    return None


def _head_sha(path: Path) -> str | None:
    """The worktree's HEAD from the admin dir's files: a resolved sha, the
    `ref:<name>` spelling when the ref cannot be resolved (still detects a
    branch switch; a tip move hides inside the skip TTL), or None when the
    .git file/admin dir cannot be read."""
    gitfile = path / ".git"
    if not gitfile.is_file():
        return None
    admin = _gitdir_of(gitfile)
    if admin is None:
        return None
    try:
        head = (admin / "HEAD").read_text(
            encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not head:
        return None
    if not head.lower().startswith("ref:"):
        return head                                   # detached: the sha itself
    ref = head.split(":", 1)[1].strip()
    return _resolve_ref(admin, ref) or f"ref:{ref}"


def _fingerprint(path: Path):
    """(dir mtime, top-level entry count, HEAD) - the cheap change signal for
    a keep classification. Direct-child creates/removes bump the mtime pair;
    a commit that leaves the tree alone moves the HEAD leg. None when any
    leg cannot be read - a fingerprint that cannot see change is worse than
    none, so the row pays the full classify instead."""
    try:
        st = path.stat()
        with os.scandir(path) as it:
            count = sum(1 for _ in it)
    except OSError:
        return None
    head = _head_sha(path)
    if head is None:
        return None
    return (st.st_mtime, count, head)


def _skips_path(settings) -> Path:
    return Path(settings.state_dir) / "janitor" / _SKIPS_NAME


class _SkipStore:
    """The keep-verdict cache at <state_dir>/janitor/done_worktrees_skips.json:
    {path: {fp, reason, row, repo_root, ts}} for rows whose last classify was
    a skippable keep. lookup() serves a cached `keep` info while the
    fingerprint and TTL hold; remember()/drop() maintain it after a fresh
    classify; flush() writes once at kind end (tmp + os.replace, the
    CursorStore pattern) and prunes rows whose dirs are gone."""
    def __init__(self, settings, ttl_hours: float):
        self._path = _skips_path(settings)
        self._ttl = float(ttl_hours) * 3600
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        self._data = data if isinstance(data, dict) else {}
        self._dirty = False

    def lookup(self, path: Path, fp, now_ts: float):
        """The cached keep info for `path`, or None: fingerprint mismatch,
        TTL expired or no record - the caller then classifies for real."""
        rec = self._data.get(str(path))
        if not isinstance(rec, dict) or rec.get("fp") != list(fp):
            return None
        try:
            if now_ts - float(rec.get("ts") or 0) >= self._ttl:
                return None
        except (TypeError, ValueError):
            return None
        return {"class": "keep", "path": str(path), "bytes": None,
                "row": str(rec.get("row") or ""),
                "reason": str(rec.get("reason") or "unchanged"),
                "repo_root": rec.get("repo_root"), "orphan": False,
                "fp_skip": True}

    def remember(self, path: Path, fp, info: dict, now_ts: float) -> None:
        self._data[str(path)] = {"fp": list(fp), "reason": info["reason"],
                                 "row": info["row"], "repo_root": info["repo_root"],
                                 "ts": now_ts}
        self._dirty = True

    def drop(self, path: Path) -> None:
        if self._data.pop(str(path), None) is not None:
            self._dirty = True

    def flush(self) -> None:
        """Write the cache once per kind pass, pruning entries for dirs no
        longer on disk (reaped or removed by hand). Never raises."""
        if not self._dirty:
            return
        self._data = {k: v for k, v in self._data.items() if Path(k).exists()}
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_name(self._path.name + ".tmp")
            tmp.write_text(json.dumps(self._data, indent=1, sort_keys=True),
                           encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError:
            pass
        self._dirty = False
