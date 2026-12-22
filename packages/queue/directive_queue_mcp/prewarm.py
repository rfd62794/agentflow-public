"""The pre-warmed dispatch worktree pool (Dispatch_Prewarm_Directive).

Every FIRST dispatch pays the same fixed setup on the critical path:
`git worktree add` against a base that may be hundreds of commits heavy,
then `runner.provision_worktree`'s `uv sync --frozen` materializing a real
per-worktree .venv (a uv project's venv is deliberately never junctioned
in - worktree.py's shared_dirs skip). On Windows that is tens of seconds
to minutes even with a warm uv cache; the pool does it off the dispatch
critical path instead.

One slot per configured repo, parked at
``WORKTREES_ROOT/_prewarm/<repo>--<n>`` as a detached-HEAD checkout of the
repo's fresh base, with shared dirs linked, worktree files copied and
provisioning already run. The `_prewarm/` nesting inherits the shell
sweep's `--` skip exactly like `_orphans/` does, and every slot carries a
`.agentflow-prewarm` marker at its root plus a `<slot>.prewarm.json`
sidecar beside it (janitor._marker_for's naming convention) so the
sweeps' explicit guard and janitor's future D2 reaper have a contract to
honour.

A claim retargets a slot in place: `checkout -B <branch> <base>` creates
the directive branch at the resolved fresh base and rewrites only the
files that moved since the warm build, then `git worktree move` puts the
slot at the conventional <repo>--<slug> path that kill/nudge/salvage all
recompute. Everything here is dispatcher trust - `worktree add/move`,
`checkout -B` and `uv sync` are all never-grantable to a sandboxed run.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from datetime import datetime
from pathlib import Path

from directive_queue_mcp import config, runner, store, worktree

#: The pool root inside WORKTREES_ROOT - no `--` in the name, so
#: kill._sweep_shells's top-level scan already skips the whole subtree
#: (the `_orphans/` precedent), and the marker file is the belt-and-
#: suspenders contract janitor's D2 dispatch_worktrees reaper must honour.
POOL_DIRNAME = "_prewarm"
#: Marker file at a slot's root: "this is a parked pool slot, not dispatched
#: work". The sweep guard and the future janitor reaper both key on it.
SLOT_MARKER = ".agentflow-prewarm"
#: The sidecar beside a slot dir holding {built_at, base_ref, base_sha,
#: lock_sha} - the staleness record refresh measures against.
SIDECAR_SUFFIX = ".prewarm.json"
#: Hard cap on slots per repo - a slot is a full checkout plus a real .venv,
#: hundreds of MB each.
SIZE_CAP = 4


def _pool_root(worktrees_root: Path) -> Path:
    return Path(worktrees_root) / POOL_DIRNAME


def _slot_path(pool: Path, repo: str, n: int) -> Path:
    return pool / f"{repo}--{n}"


def _sidecar(slot: Path) -> Path:
    """The <slot>.prewarm.json sibling, janitor._marker_for's convention."""
    return slot.with_name(slot.name + SIDECAR_SUFFIX)


def _lock_sha(repo_root: Path) -> str:
    """sha256 of the repo's uv.lock - the provisioning input. "" when the
    repo has no lockfile (a non-uv repo's provision is a no-op anyway)."""
    lock = Path(repo_root) / "uv.lock"
    try:
        return hashlib.sha256(lock.read_bytes()).hexdigest()
    except OSError:
        return ""


def _read_sidecar(slot: Path) -> dict:
    try:
        data = json.loads(_sidecar(slot).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _registered(repo_root: Path, slot: Path, git) -> bool:
    """Is `slot` a live entry in `git worktree list`? A registration gone
    (dir copied by hand, prune already ran) means the dir is not a worktree
    at all."""
    out = git(repo_root, "worktree", "list", "--porcelain")
    if out.returncode != 0:
        return False
    want = os.path.normcase(os.path.normpath(str(slot)))
    for line in (out.stdout or "").splitlines():
        if line.startswith("worktree ") and \
                os.path.normcase(os.path.normpath(line[9:].strip())) == want:
            return True
    return False


def _clean(path: Path, git) -> bool:
    """`git status --porcelain` empty, ignoring the pool's own marker - the
    marker is pool metadata, not worktree dirt, and without the exception
    every slot would read dirty and be dropped."""
    out = git(path, "status", "--porcelain")
    if out.returncode != 0:
        return False
    for line in (out.stdout or "").splitlines():
        entry = line[3:] if len(line) > 3 else line
        if entry.strip() != SLOT_MARKER:
            return False
    return True


def _drop(repo_root: Path, slot: Path, git) -> None:
    """Remove a slot wholesale: junctions first (git will not remove a dir
    that still holds them), then the registration, then the marker and
    sidecar. Best-effort - a failed drop leaves evidence for a human."""
    worktree.unlink_shared_dirs(slot)
    git(repo_root, "worktree", "remove", "--force", str(slot))
    for marker in (slot / SLOT_MARKER, _sidecar(slot)):
        try:
            marker.unlink()
        except OSError:
            pass
    try:
        os.rmdir(slot)
    except OSError:
        pass


def _slot_stale_reason(repo_root: Path, slot: Path, base: str, git) -> str | None:
    """Why the slot's contents are behind the dispatch's resolved base, or
    None. Claim still takes a stale slot - `checkout -B` refreshes the files
    and provision_worktree re-runs - so this is observability (hit vs stale
    in runs.jsonl), never a refuse."""
    data = _read_sidecar(slot)
    recorded_lock = data.get("lock_sha")
    if recorded_lock is not None and recorded_lock != _lock_sha(repo_root):
        return "lock changed"
    recorded_sha = str(data.get("base_sha") or "")
    if recorded_sha:
        tip = git(repo_root, "rev-parse", "--verify", "--quiet", base)
        if tip.returncode == 0 and tip.stdout.strip() != recorded_sha:
            return "base moved"
    return None


def claim(repo_root: Path, branch: str, base: str, worktrees_root: Path,
          *, info_out: dict | None = None, git=None) -> Path | None:
    """Take the repo's first pool slot and retarget it for this dispatch.

    Returns the conventional worktree path on success, None on any miss -
    the caller then takes the cold create_worktree path exactly as today,
    so a missing, dirty, stale or broken slot never blocks a dispatch.
    `info_out`, when given, receives {"result": "hit"|"stale"|"miss"|"cold",
    "reason": ...} for the dispatch note and the runs.jsonl record. Never
    raises into _dispatch.
    """
    git = git or store.git
    info = info_out if info_out is not None else {}
    repo_root = Path(repo_root)
    worktrees_root = Path(worktrees_root)

    def result(kind: str, reason: str = "") -> None:
        info["result"] = kind
        info["reason"] = reason

    try:
        cfg = config.prewarm_settings()
        if not cfg.get("enabled"):
            result("cold", "disabled")
            return None
        if repo_root.name in config.PROTECTED_REPOS:
            # Protected repos never get slots - nothing dispatches into them.
            result("cold", "protected repo")
            return None
        pool = _pool_root(worktrees_root)
        slot = None
        try:
            for entry in sorted(pool.iterdir()):
                if entry.is_dir() and entry.name.startswith(f"{repo_root.name}--"):
                    slot = entry
                    break
        except OSError:
            slot = None
        if slot is None:
            result("miss", "no warm slot")
            return None
        return _claim_slot(repo_root, slot, branch, base, worktrees_root,
                           info, git)
    except Exception as exc:                                        # noqa: BLE001
        result("miss", f"claim failed: {exc}")
        return None


def _claim_slot(repo_root: Path, slot: Path, branch: str, base: str,
                worktrees_root: Path, info: dict, git) -> Path | None:
    """The claim proper. Any failed step drops the attempt (and the slot -
    a slot that failed verification is no longer trustworthy); a branch the
    checkout created is deleted again, the created_worktree rule the cold
    path applies to its own worktree."""
    target = worktrees_root / f"{repo_root.name}--{branch.split('/', 1)[-1]}"

    def miss(reason: str) -> None:
        info["result"] = "miss"
        info["reason"] = reason
        return None

    if not _registered(repo_root, slot, git):
        _drop(repo_root, slot, git)
        return miss("slot not registered")
    if not _clean(slot, git):
        _drop(repo_root, slot, git)
        return miss("slot dirty")
    # `checkout -B` would silently RESET an existing branch's tip, which the
    # cold path refuses ("already exists; reuse or delete it first") - keep
    # the claim inside the same contract instead of discarding unseen work.
    if git(repo_root, "rev-parse", "--verify", "--quiet", branch).returncode == 0:
        return miss("branch already exists")
    stale = _slot_stale_reason(repo_root, slot, base, git)

    moved = False
    try:
        checkout = git(slot, "checkout", "-B", branch, base)
        if checkout.returncode != 0:
            detail = (checkout.stderr or checkout.stdout or "").strip()
            raise RuntimeError(f"checkout -B failed: {detail[:120]}")
        moved_result = git(repo_root, "worktree", "move", str(slot), str(target))
        if moved_result.returncode != 0:
            detail = (moved_result.stderr or moved_result.stdout or "").strip()
            raise RuntimeError(f"worktree move failed: {detail[:120]}")
        moved = True
        if not _clean(target, git):
            raise RuntimeError("claimed worktree is dirty at the target")
    except Exception as exc:                                        # noqa: BLE001
        # Failure cleanup: the dispatcher created whatever exists this
        # attempt and may destroy it - worktree first, then the branch it
        # created (never one that predates the claim).
        _drop(repo_root, target if moved else slot, git)
        try:
            if git(repo_root, "rev-parse", "--verify", "--quiet",
                   branch).returncode == 0:
                git(repo_root, "branch", "-D", branch)
        except Exception:                                           # noqa: BLE001
            pass
        info["result"] = "miss"
        info["reason"] = str(exc)[:160]
        return None
    # The claimed worktree is now an ordinary dispatch worktree: it MUST NOT
    # carry the pool marker, or the sweeps' guard would treat real work as a
    # parked slot.
    for marker in (target / SLOT_MARKER, _sidecar(slot)):
        try:
            marker.unlink()
        except OSError:
            pass
    info["result"] = "stale" if stale else "hit"
    if stale:
        info["reason"] = stale
    return target


def _slot_status(repo_root: Path, slot: Path, cfg: dict, git) -> str | None:
    """None when the slot is healthy, else the reason it is not:
    "missing", "unregistered", "dirty", "lock changed", "<n> commits
    behind". The staleness bound governs pool health only - a drifting
    slot is still claimed correctly, just with a bigger checkout delta."""
    if not slot.is_dir():
        return "missing"
    if not _registered(repo_root, slot, git):
        return "unregistered"
    if not _clean(slot, git):
        return "dirty"
    data = _read_sidecar(slot)
    recorded_lock = data.get("lock_sha")
    if recorded_lock is not None and recorded_lock != _lock_sha(repo_root):
        return "lock changed"
    recorded_sha = str(data.get("base_sha") or "")
    base_ref = str(data.get("base_ref") or "")
    if recorded_sha and base_ref:
        out = git(repo_root, "rev-list", "--count", f"{recorded_sha}..{base_ref}")
        if out.returncode != 0:
            return "base unreadable"
        try:
            behind = int(out.stdout.strip() or 0)
        except ValueError:
            return "base unreadable"
        if behind > int(cfg.get("max_stale_commits", 50)):
            return f"{behind} commits behind"
    return None


def _build(repo_root: Path, slot: Path, base: str, git, provision) -> str:
    """Materialize one slot: detached worktree at `base`, shared dirs linked,
    manifest files copied, provisioned - then the marker pair that makes the
    slot legible to the sweeps. A failed provisioning removes the slot: a
    half-built slot is never parked. Returns the built-on sha."""
    result = git(repo_root, "worktree", "add", "--detach", str(slot), base)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(detail or "git worktree add failed")
    try:
        worktree.link_shared_dirs(repo_root, slot)
        worktree.copy_worktree_files(repo_root, slot)
        provision(repo_root, slot)
    except Exception:
        _drop(repo_root, slot, git)
        raise
    sha = git(slot, "rev-parse", "HEAD").stdout.strip()
    (slot / SLOT_MARKER).write_text(
        "agentflow prewarm slot - dispatcher infrastructure, not dispatched work\n",
        encoding="utf-8")
    _sidecar(slot).write_text(json.dumps({
        "built_at": datetime.now().isoformat(timespec="seconds"),
        "base_ref": base,
        "base_sha": sha,
        "lock_sha": _lock_sha(repo_root),
    }) + "\n", encoding="utf-8")
    return sha


def refresh(settings=None, *, cfg=None, worktrees_root=None, git=None,
            provision=None, disk_free=None) -> list[str]:
    """One pool-maintenance pass; returns the lines the tick logs.

    Gated on [dispatch.prewarm] enabled exactly like the janitor pass's own
    [janitor] gate - disabled or an empty repos list is a no-op. For each
    configured repo at most ONE missing-or-stale slot is rebuilt: a build is
    a `worktree add` + `uv sync`, the same cost a dispatch used to pay, and
    the tick's cadence must not eat it wholesale.
    """
    lines: list[str] = []
    cfg = config.prewarm_settings() if cfg is None else dict(cfg)
    if not cfg.get("enabled"):
        return lines
    repos = [str(r) for r in (cfg.get("repos") or [])]
    if not repos:
        return lines
    git = git or store.git
    provision = provision or runner.provision_worktree
    disk_free = disk_free or (lambda p: shutil.disk_usage(p).free)
    root = Path(worktrees_root) if worktrees_root is not None else config.WORKTREES_ROOT
    workspace = Path(getattr(settings, "workspace", None) or config.WORKSPACE_ROOT)
    protected = set(config.PROTECTED_REPOS)
    if settings is not None:
        protected |= set(getattr(settings, "protected", None) or ())
    min_free = float(cfg.get("min_free_gb", 10)) * (1024 ** 3)
    size = int(cfg.get("size", 1))
    pool = _pool_root(root)
    for repo in repos:
        if repo in protected:
            continue                    # protected repos never get slots
        repo_root = workspace / repo
        if not repo_root.is_dir():
            continue
        for n in range(size):
            slot = _slot_path(pool, repo, n)
            verdict = _slot_status(repo_root, slot, cfg, git)
            if verdict is None:
                continue
            if verdict in ("unregistered", "dirty"):
                _drop(repo_root, slot, git)
                lines.append(f"prewarm: dropped {repo}-{n} ({verdict})")
                verdict = "missing"
            try:
                pool.mkdir(parents=True, exist_ok=True)
                if disk_free(root) < min_free:
                    lines.append(f"prewarm: skipped {repo}-{n} "
                                 f"(disk below {cfg.get('min_free_gb', 10)}GB floor)")
                    break
                resolved = worktree.fresh_base(repo_root, store.default_branch(repo_root))
                if slot.exists():
                    # A stale slot's old build goes first - worktree add
                    # refuses an existing path.
                    _drop(repo_root, slot, git)
                sha = _build(repo_root, slot, resolved, git, provision)
            except Exception as exc:                                    # noqa: BLE001
                lines.append(f"prewarm: build failed {repo}-{n} ({exc})")
                break
            verb = "built" if verdict == "missing" else "rebuilt"
            suffix = f" at {sha[:7]}" if verb == "built" else f" ({verdict})"
            lines.append(f"prewarm: {verb} {repo}-{n}{suffix}")
            break        # at most one build per repo per pass
    return lines
