"""Shared dependency-only venvs for dispatch worktrees ([janitor.venv_share]).

One pool per (repo, sha256(uv.lock)) under <state_dir>/venv-pool/<repo>-<hash12>/.venv,
built once by ``uv sync --frozen --no-install-project`` (deps only - no editable
install for a worktree's ``uv run`` to repoint, the failure the .venv skip in
worktree.shared_dirs documents). An eligible worktree's ``.venv`` is a junction
to the pool (link_shared_dirs's ``mklink /J``; no admin), and its run env gets
UV_NO_SYNC=1 so ``uv run`` never syncs the shared pool. Opt-in per repo, off by
default; a real .venv is never removed or rewritten.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import time
import tomllib
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
POOL_DIR = "venv-pool"            # <state_dir>/venv-pool/<repo>-<hash12>/
BUILD_LOCK_STALE_S = 30 * 60      # an older .build.lock is an abandoned build
UNUSED_AGE_S = 7 * 86400          # unreferenced and older than this: GC-eligible

def _is_link(path: Path) -> bool:
    """A junction is not a symlink to is_symlink(); both have to be checked."""
    return path.is_symlink() or getattr(os.path, "isjunction", lambda _: False)(str(path))

def _share_settings() -> tuple[dict, Path | None]:
    """([janitor.venv_share] normalized, <state_dir>/venv-pool) - fail-soft:
    an unloadable install config means the feature is off."""
    try:
        from agentflow_loop import config as loop_config
        settings = loop_config.load()
        raw = (getattr(settings, "janitor", None) or {}).get("venv_share") or {}
        state_dir = getattr(settings, "state_dir", None)
        return ({"enabled": bool(raw.get("enabled", False)),
                 "repos": [str(r) for r in raw.get("repos") or []]},
                None if state_dir is None else Path(state_dir) / POOL_DIR)
    except Exception:                                                    # noqa: BLE001
        return {"enabled": False, "repos": []}, None

def ineligible_reason(repo_root: Path, workdir: Path, commands) -> str | None:
    """None when the worktree may share a pool venv; else the one-line reason it
    keeps today's private ``uv sync --frozen``."""
    workdir = Path(workdir)
    try:
        lock = (workdir / "uv.lock").read_bytes()
        data = tomllib.loads((workdir / "pyproject.toml").read_text(encoding="utf-8"))
        if lock != (Path(repo_root) / "uv.lock").read_bytes() or data != tomllib.loads(
                (Path(repo_root) / "pyproject.toml").read_text(encoding="utf-8")):
            return "uv.lock/pyproject.toml differs from the base checkout"
    except (OSError, tomllib.TOMLDecodeError):
        return "uv.lock/pyproject.toml missing or unreadable"
    uv = (data.get("tool") or {}).get("uv") or {}
    if "workspace" in uv:
        return "[tool.uv.workspace] project"
    if any(isinstance(s, dict) and ("path" in s or "editable" in s)
           for s in (uv.get("sources") or {}).values()):
        return "[tool.uv.sources] path/editable source"
    if list(commands) != ["uv sync --frozen"]:
        return "non-default setup plan"
    return None

def _dir_bytes(root: Path) -> int:
    """Byte total; junctions/symlinks are never descended."""
    total = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not _is_link(Path(dirpath, d))]
        for name in filenames:
            with suppress(OSError):
                total += os.lstat(os.path.join(dirpath, name)).st_size
    return total

def _take_lock(lock: Path, now: float) -> bool:
    """Create-exclusive <lock>; a stale one is an abandoned build, taken over."""
    for _ in range(2):                              # two tries cover a takeover race
        try:
            os.close(os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            return True
        except FileExistsError:
            with suppress(OSError):
                if now - lock.stat().st_mtime <= BUILD_LOCK_STALE_S:
                    return False                    # a live build holds it
                lock.unlink()                        # abandoned: take the build over
    return False

def _ready(pool: Path) -> bool:
    """A pool is usable only once meta.json exists - written after a successful
    build, never while uv is still creating .venv (uv makes .venv first)."""
    return (pool / "meta.json").is_file() and (pool / ".venv").is_dir()

def ensure_pool(pool: Path, workdir: Path, *, repo: str, sha: str, build, env: dict,
                timeout: float, now: float | None = None) -> bool:
    """The pool is READY (``<pool>/meta.json`` marker + ``.venv``) after this
    call - built once under ``<pool>/.build.lock``; UV_PROJECT_ENVIRONMENT points
    the sync at the pool. A partial .venv (failed/timed-out/abandoned build) has
    no marker: it is never linked, and is deleted so the next caller rebuilds."""
    pool, venv, meta = Path(pool), Path(pool) / ".venv", Path(pool) / "meta.json"
    if _ready(pool):
        return True
    with suppress(OSError):
        pool.mkdir(parents=True, exist_ok=True)
    if not _take_lock(pool / ".build.lock", time.time() if now is None else now):
        return False                                # a live build holds it; stay private
    try:
        if _ready(pool):                            # finished while we took the lock
            return True
        shutil.rmtree(venv, ignore_errors=True)     # unmarked .venv = partial; start clean
        meta.unlink(missing_ok=True)
        code = 1
        with suppress(OSError, subprocess.TimeoutExpired):
            code, _ = build("uv sync --frozen --no-install-project", workdir, timeout,
                            {**env, "UV_PROJECT_ENVIRONMENT": str(venv)})
        try:
            if code != 0 or not venv.is_dir():
                raise OSError("pool build failed")
            meta.write_text(json.dumps(
                {"repo": repo, "lock_sha": sha, "bytes": _dir_bytes(venv),
                 "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds")},
                indent=2), encoding="utf-8")
        except OSError:
            shutil.rmtree(venv, ignore_errors=True)
            meta.unlink(missing_ok=True)
            return False
        return True
    finally:
        (pool / ".build.lock").unlink(missing_ok=True)

def link_venv(venv: Path, workdir: Path) -> bool:
    """``<workdir>/.venv`` as a junction to the pool venv; never overwrites an
    existing .venv."""
    target = Path(workdir) / ".venv"
    if target.exists() or _is_link(target):
        return False
    try:
        subprocess.run(["cmd", "/c", "mklink", "/J", str(target), str(venv)],
                       capture_output=True, check=True, creationflags=_NO_WINDOW) \
            if os.name == "nt" else os.symlink(venv, target, target_is_directory=True)
    except (OSError, subprocess.SubprocessError):
        return False
    return True

def unlink_venv(workdir: Path) -> bool:
    """Drop ``<workdir>/.venv`` when it LINKS into a venv pool - never a real
    venv, never the link's target (a stale junction would let the private
    ``uv sync`` that follows write into the shared pool)."""
    target = Path(workdir) / ".venv"
    with suppress(OSError):
        if _is_link(target) and POOL_DIR in target.resolve().parts:
            (os.unlink if target.is_symlink() else os.rmdir)(target)
            return True
    return False

def _norm(path: Path) -> str:
    with suppress(OSError):
        return os.path.normcase(str(Path(path).resolve()))
    return os.path.normcase(str(path))

def run_env(workdir) -> dict:
    """UV_NO_SYNC=1 for a run whose .venv links into the pool (os.path only:
    launch tests fake os.name, where platform-flavored Path() would fail)."""
    link = os.path.join(str(workdir), ".venv")
    with suppress(OSError):
        linked = os.path.islink(link) or getattr(os.path, "isjunction", lambda _: False)(link)
        pooled = (os.sep + POOL_DIR + os.sep) in os.path.join(os.path.realpath(link), "")
        if linked and pooled:
            return {"UV_NO_SYNC": "1"}
    return {}

def share_venv(repo_root: Path, workdir: Path, commands, *, build, cfg=None,
               pool_root=None, env=None, timeout: float = 600.0) -> tuple | None:
    """Provisioning decision for one worktree: None when the feature is off
    (private plan runs byte-for-byte as today, no note); else (linked, note) -
    linked means .venv is the pool junction and NO setup commands run."""
    if cfg is None or pool_root is None:
        default_cfg, default_root = _share_settings()
        cfg = cfg if cfg is not None else default_cfg
        pool_root = pool_root if pool_root is not None else default_root
    if not cfg.get("enabled"):
        return None
    repo_root, workdir = Path(repo_root), Path(workdir)
    if repo_root.name.lower() not in {r.lower() for r in cfg.get("repos") or []}:
        return None                                 # not opted in: byte-for-byte
    reason = ineligible_reason(repo_root, workdir, commands)
    if reason is not None:
        unlink_venv(workdir)                # a stale pool link must not meet the private sync
        return False, f"venv-share skipped: {reason}"
    if pool_root is None:
        return False, "venv-share skipped: no install.state_dir"
    sha = hashlib.sha256((workdir / "uv.lock").read_bytes()).hexdigest()
    pool, link = Path(pool_root) / f"{repo_root.name}-{sha[:12]}", workdir / ".venv"
    linked = _is_link(link) and _norm(link) == _norm(pool / ".venv")
    if _is_link(link) and not linked:
        unlink_venv(workdir)                    # stale pool link dropped; foreign links stay
    if not linked and (link.exists() or _is_link(link)):
        return False, "venv-share skipped: existing .venv"
    if not ensure_pool(pool, workdir, repo=repo_root.name, sha=sha, build=build,
                       env=env or {}, timeout=timeout):
        return False, "venv-share skipped: pool build failed"
    if linked or link_venv(pool / ".venv", workdir):
        return True, f"venv-share: {pool.name}"
    return False, "venv-share skipped: .venv link failed"

def unused_pools(pool_root: Path, worktrees_root: Path, *,
                 now: float | None = None) -> list[Path]:
    """Pool dirs no worktree's .venv junction resolves to and older than 7
    days - a later janitor kind reaps this list; here it only lists."""
    now = time.time() if now is None else now
    referenced = {_norm(v) for pat in ("*/.venv", "*/*/.venv")
                  for v in Path(worktrees_root).glob(pat) if _is_link(v)}
    with suppress(OSError):
        return [p for p in sorted(Path(pool_root).iterdir())
                if p.is_dir() and p.stat().st_mtime <= now - UNUSED_AGE_S
                and _norm(p) not in referenced and _norm(p / ".venv") not in referenced]
    return []

def weight_report(worktrees_root: Path) -> list[dict]:
    """Per-worktree {path, venv_bytes, has_torch, is_junction} for the disk
    report - a linked .venv counts 0 (the pool is weighed at its own path)."""
    rows = []
    with suppress(OSError):
        for wt in sorted(Path(worktrees_root).iterdir()):
            if not wt.is_dir():
                continue
            venv, linked = wt / ".venv", _is_link(wt / ".venv")
            rows.append({"path": str(wt), "is_junction": linked,
                         "venv_bytes": 0 if linked else _dir_bytes(venv),
                         "has_torch": (venv / "Lib" / "site-packages" / "torch").is_dir()
                         or any((venv / "lib").glob("*/site-packages/torch"))})
    return rows
