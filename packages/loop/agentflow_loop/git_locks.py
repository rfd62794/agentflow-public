"""Reap a stranded git lock file once its owner is provably gone.

2026-10-03: `git fetch` in an install's live checkout failed three times in a row
- a `refs/remotes/origin/claude/mailbox-relay.lock` left behind by a killed or
racing git blocked every relay fetch until it was removed by hand. This module is
the recovery half of that fix (the leak's cause is a different directive): find
git's own lock files, prove no live process can own the one found, unlink it.

Only files matching GIT_LOCK_PATTERNS - git's own lock names, relative to the
repo's git common dir - are ever candidates. AgentFlow's own lock files live in
the same directory and are held on purpose: agentflow-queue.lock
(store.LOCK_FILE_NAME), agentflow-verify-lane.lock (verify_lane.LOCK_NAME) and
agentflow-entities.lock (entity_tokens._LOCK_NAME). The allow-list - not a
deny-list - is what excludes them, so any name git or a future wrapper adds is
left alone by default.

A lock file is NOT quarantined to <state_dir>/janitor/trash/ the way a reaped
directory is: it is a few bytes of transient git state, and restoring it would
re-break the repo it came from. The janitor log entry carries the recorded
`content` instead (the first 80 bytes - a ref lock holds one sha), so nothing is
lost.

Pure functions take everything they read as arguments; filesystem and process
reads live in thin wrappers so tests fake them (the precheck.py seam pattern).
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

KIND = "git_locks"

#: The only files this module may ever touch, relative to the git common dir.
GIT_LOCK_PATTERNS = (
    "index.lock", "HEAD.lock", "config.lock", "packed-refs.lock",
    "shallow.lock", "FETCH_HEAD.lock", "ORIG_HEAD.lock", "REBASE_HEAD.lock",
    "refs/**/*.lock",
    "worktrees/*/index.lock", "worktrees/*/HEAD.lock",
)

#: A lock younger than this can still be held by a slow-but-live git - never reap.
MIN_AGE_S = 120


def find(common_dir: Path) -> list[Path]:
    """Every existing file under the git common dir matching GIT_LOCK_PATTERNS."""
    common = Path(common_dir)
    found = set()
    for pattern in GIT_LOCK_PATTERNS:
        try:
            for p in common.glob(pattern):
                if p.is_file():
                    found.add(p)
        except OSError:
            continue                    # an unreadable dir finds nothing, not errors
    return sorted(found)


def _git_process(row: dict) -> bool:
    """A git process row: git.exe/git itself or a git-* child (git-remote-https.exe)."""
    name = str(row.get("name") or "").lower()
    return name in ("git", "git.exe") or name.startswith("git-")


def ownerless(lock: Path, now, processes, min_age_s: float = MIN_AGE_S) -> str | None:
    """The proof that `lock` is stranded, or a keep outcome:
    None = keep silently (too young, or the file cannot be stat'd at all); a
    janitor._KEEP_REASONS value = keep but report it ("in use" when a live git
    process was created at or before the lock's mtime, "process list unavailable"
    when the table is empty or unreadable - an empty table is never proof);
    anything else = the reason string to reap on.

    A process started AFTER a lock file existed cannot be its owner, so a box
    constantly spawning short-lived git (a test suite does) still gets a
    decision: only a live git whose `created` <= the lock's mtime keeps it.
    """
    try:
        mtime = Path(lock).stat().st_mtime
    except OSError:
        return None
    now_s = now.timestamp() if isinstance(now, datetime) else float(now)
    age = now_s - mtime
    if age < min_age_s:
        return None
    if not processes:
        return "process list unavailable"   # fail closed - age alone is not proof
    for row in processes:
        if not _git_process(row):
            continue
        try:
            created = float(row.get("created") or 0)
        except (TypeError, ValueError):
            created = 0.0                 # unknown start: could own anything, keep it
        if created <= mtime:
            return "in use"
    return f"age {age:.0f}s, no live git process old enough to own it"


def reap(lock: Path, reason: str, settings, *, dry_run: bool) -> dict:
    """Unlink one proven-ownerless lock (or only describe it under dry_run).
    Returns {"path", "reason", "bytes", "content"} where content is the first 80
    bytes - a ref lock holds one sha; recording it means nothing is lost. A
    FileNotFoundError on unlink is success: the owner finished in between."""
    lock = Path(lock)
    size, content = 0, b""
    try:
        size = lock.stat().st_size
        content = lock.read_bytes()[:80]
    except OSError:
        pass
    if not dry_run:
        try:
            lock.unlink()
        except FileNotFoundError:
            pass
    return {"path": str(lock), "reason": reason, "bytes": size,
            "content": content.decode("utf-8", errors="replace")}


def list_processes() -> list[dict]:
    """The process table in the shape janitor._list_processes returns - the seam
    callers without a janitor seams namespace (mailbox_relay's fetch) use."""
    from agentflow_loop import janitor
    return janitor._list_processes()


def _common_dir(repo_root: Path, git) -> Path | None:
    """The git common dir `git rev-parse --git-common-dir` reports for repo_root,
    resolved to absolute - never assume <repo>/.git (a linked worktree's common
    dir lives under the primary checkout's). None when git cannot answer."""
    try:
        code, out = git(Path(repo_root), "rev-parse", "--git-common-dir")
    except Exception:                                                # noqa: BLE001
        return None
    if code != 0 or not str(out).strip():
        return None
    path = Path(str(out).strip())
    return path if path.is_absolute() else (Path(repo_root) / path).resolve()


def git_locks(settings, now, seams, out, ctx) -> None:
    """The janitor kind's pass: every repo seams.repos() lists (protected repos
    skipped), every stranded git lock under its common dir reaped - and every
    keep worth knowing about reported. Obeys ctx["dry_run"] and ctx["caps"]
    exactly like the other kinds; a too-young lock is kept silently."""
    from agentflow_loop import janitor, janitor_budget
    try:
        repos = [str(r) for r in seams.repos()]
    except Exception as exc:                                         # noqa: BLE001
        out["errors"].append(f"{KIND}: repo list failed: {exc}")
        return
    try:
        table = getattr(seams, "list_processes", None) or list_processes
        procs = list(table() or [])
    except Exception:                                                # noqa: BLE001
        procs = []                       # unreadable: every lock kept with its reason
    for repo in janitor_budget.budgeted_rows(ctx, KIND, repos, out):
        if seams.is_protected(repo):
            continue                    # protected repos are never touched
        common = _common_dir(Path(settings.workspace) / repo, seams.git)
        if common is None:
            out["skipped"].append(f"{KIND}: {repo} - git common dir unreadable")
            continue
        for lock in find(common):
            try:
                proof = ownerless(lock, now, procs)
            except Exception as exc:                                 # noqa: BLE001
                out["errors"].append(f"{KIND}: {lock}: proof failed: {exc}")
                continue
            if proof is None:
                continue                # simply too young (or already gone): quiet
            if proof in janitor._KEEP_REASONS:
                out["skipped"].append(f"{KIND}: {lock} - {proof}")
                continue
            caps, cap_cfg = ctx["caps"], ctx["cfg"]
            if caps["count"] >= cap_cfg["max_per_pass"]:
                out["skipped"].append(f"{KIND}: {lock} - max_per_pass reached")
                continue
            if caps["bytes"] + lock_size(lock) > cap_cfg["max_bytes_per_pass"]:
                out["skipped"].append(f"{KIND}: {lock} - max_bytes_per_pass reached")
                continue
            dry = ctx["dry_run"]
            try:
                info = reap(lock, proof, settings, dry_run=dry)
            except OSError as exc:
                out["errors"].append(f"{KIND}: {lock}: reap failed: {exc}")
                continue
            caps["count"] += 1
            caps["bytes"] += info["bytes"]
            action = "would reap" if dry else "reaped"
            out["reaped"].append(f"{KIND}: {lock} -> {action} ({proof})")
            if ctx["log"]:
                janitor._log(settings, {"kind": KIND, "path": str(lock),
                                        "proof": proof, "bytes": info["bytes"],
                                        "content": info["content"], "dry_run": dry})


def lock_size(lock: Path) -> int:
    """The lock's byte size for the caps ledger; 0 when unreadable - a lock is a
    few bytes, so erring toward the cap costs nothing and keeps the check simple."""
    try:
        return Path(lock).stat().st_size
    except OSError:
        return 0
