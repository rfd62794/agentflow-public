"""The janitor's quarantine machinery: the shared move/log/delete helpers every
kind reaps through (Tick_Flow_Watch WP2/WP5 split).

Split out of janitor.py for the 600-line ratchet; janitor.py re-exports the
names so the kind modules' `janitor._quarantine`/`._reap`/`._log` call sites
are unchanged. The purge half (dated trash folders, budgeted and honest) lives
in janitor_trash. Nothing here imports janitor at module level - `ledgers`
resolves lazily inside `_log`, the same cycle-free pattern the kind modules
already use.
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

def _dir_bytes(path: Path, alive=None) -> int:
    """Best-effort byte size (a verify dir carries a full .venv); 0 when unreadable -
    the bytes cap then errs toward reaping, which quarantine makes recoverable anyway.
    `alive` is the pass gate's poll (janitor_budget.alive_of), consulted between
    walked directories and every 256 files so one row's walk cannot outlive the
    pass budget; a dead gate returns the partial total, which carries the same
    err-toward-reaping bias as an unreadable dir."""
    total, seen = 0, 0
    try:
        for root, _dirs, files in os.walk(path):
            if alive is not None and not alive():
                break
            for name in files:
                seen += 1
                if alive is not None and not seen % 256 and not alive():
                    return total
                try:
                    total += (Path(root) / name).lstat().st_size
                except OSError:
                    continue
    except OSError:
        return 0
    return total


def _unlink(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def _age_hours(path: Path, now: datetime) -> float | None:
    """Directory age in hours from mtime, or None when the path cannot be stat'd."""
    try:
        return (now.timestamp() - path.stat().st_mtime) / 3600
    except OSError:
        return None


def _unlink_links(root: Path, alive=None) -> int:
    """Defensive pre-pass before a recursive delete or move of `root`: unlink every
    junction/symlink found anywhere under it (not just the known dependency-folder
    names), leaving the real directory each one points at untouched, then removes them
    so the later rmtree/move only ever walks real files and real directories.

    Belt-and-suspenders over Python 3.12's own junction-aware rmtree/move: this makes
    the safety property explicit and testable rather than an implicit interpreter
    behaviour, for the one case that matters here - a quarantined dir inherited a
    verify worktree's node_modules/.venv junctions because the process was killed
    before verify.py's own cleanup (_cleanup/unlink_shared_dirs) ran.

    os.walk with topdown=True and dirs pruned in place: a junction/symlink dir is
    removed from dirnames whether or not the unlink succeeds - descending into one
    would walk the LIVE target and unlink real links inside it, which is worse than
    leaving the link for the caller's own junction-aware rmtree/move to deal with.
    Returns the count unlinked. Never raises.

    `alive` is the pass gate's poll, consulted between walked directories: a
    dead gate ends the sweep early and whatever links remain are still safe -
    the caller's own junction-aware rmtree/move and the trash purge's link
    pruning deal with them; the sweep is belt-and-suspenders, never the last
    line of defence.
    """
    from directive_queue_mcp.worktree import _is_link
    root = Path(root)
    count = 0
    if not root.is_dir() or _is_link(root):
        return count
    for dirpath, dirnames, _filenames in os.walk(root, topdown=True):
        if alive is not None and not alive():
            break                    # dead gate: the walk must not outlive the pass
        keep = []
        for name in dirnames:
            p = Path(dirpath) / name
            if _is_link(p):
                try:
                    os.rmdir(p)
                except OSError:
                    try:
                        os.unlink(p)
                    except OSError:
                        continue    # locked: pruned anyway - never walked into
                count += 1
                continue                    # link dirs are never descended into
            keep.append(name)
        dirnames[:] = keep
    return count


def _quarantine_dest(settings, path: Path, now: datetime) -> Path:
    return (Path(settings.state_dir) / "janitor" / "trash" / f"{now:%Y-%m-%d}"
            / f"{path.name}-{uuid.uuid4().hex[:8]}")


def quarantine_result(settings, path: Path, now: datetime, *, dry_run: bool,
                      alive=None):
    """quarantine_result -> (destination string, OSError or None).

    Same move as _quarantine, with the operating-system error preserved for
    the caller that must report why a rename was refused. Never raises for an
    OSError; dry_run is (destination, None) and touches nothing.
    """
    dest = _quarantine_dest(settings, path, now)
    error = None
    if not dry_run:
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            _unlink_links(path, alive=alive)
            os.rename(path, dest)
        except OSError as exc:
            error = exc
    return str(dest), error


def _quarantine(settings, path: Path, now: datetime, *, dry_run: bool,
                alive=None) -> str:
    """Move `path` to <state_dir>/janitor/trash/<YYYY-MM-DD>/<name>-<uid8>/ and return that
    string (the action to log), or the same string un-moved when dry_run. Never raises - a
    move failure is appended to out["errors"] by the caller, never to this function's return.
    The move is `os.rename` only: shutil.move's cross-volume fallback is copy+delete, which
    is not atomic - a locked file leaves a half-deleted source AND a full quarantine copy
    (F4). An OSError leaves `path` untouched; the caller treats it as busy. `alive`
    bounds the pre-move link sweep the same way it bounds _reap's size walk."""
    dest, _error = quarantine_result(settings, path, now, dry_run=dry_run, alive=alive)
    return dest


def _reap(settings, path: Path, kind: str, proof: str, now, out, ctx, *,
          after=None) -> None:
    """Quarantine-first reap under the per-pass caps. `after()` runs only after a real
    move succeeded (marker cleanup, worktree deregistration) - never on a dry run and
    never on a move that failed. Both tree walks inside the reap (the size read and
    the link sweep) poll the ctx gate: a single row cannot outlive the pass budget
    (Janitor_Pass_Budget_Inner_Directive item 3)."""
    from agentflow_loop import janitor_budget
    cfg, caps, dry_run = ctx["cfg"], ctx["caps"], ctx["dry_run"]
    if caps["count"] >= cfg["max_per_pass"]:
        out["skipped"].append(f"{kind}: {path} - max_per_pass reached")
        return
    alive = janitor_budget.alive_of(ctx)
    size = _dir_bytes(path, alive=alive)
    if caps["bytes"] + size > cfg["max_bytes_per_pass"]:
        out["skipped"].append(f"{kind}: {path} - max_bytes_per_pass reached")
        return
    dest, error = quarantine_result(settings, path, now, dry_run=dry_run, alive=alive)
    if not dry_run and path.exists():
        why = str(error) if error is not None else "unknown error"
        out["errors"].append(f"{kind}: {path}: quarantine move failed: {why}")
        if ctx["log"]:
            _log(settings, {"kind": kind, "path": str(path), "proof": proof,
                            "error": why, "bytes": size, "dry_run": dry_run})
        return
    caps["count"] += 1
    caps["bytes"] += size
    if after is not None and not dry_run:
        try:
            after()
        except Exception as exc:                                     # noqa: BLE001
            out["errors"].append(f"{kind}: {path}: post-reap step failed: {exc}")
    out["reaped"].append(f"{kind}: {path} -> {dest} ({proof})")
    if ctx["log"]:
        _log(settings, {"kind": kind, "path": str(path), "proof": proof,
                        "quarantined_to": dest, "bytes": size, "dry_run": dry_run})


def _log(settings, entry: dict) -> None:
    """One JSON line per action, appended to <state_dir>/janitor.jsonl through
    ledgers.append - v-stamped and self-rotating (WP5: the registry now gives
    janitor.jsonl a 30d retention and a 40 MB cap). Never raises."""
    entry = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), **entry}
    try:
        safe = json.loads(json.dumps(entry, default=str))
        from agentflow_loop import ledgers
        if ledgers.append(settings.state_dir, "janitor", safe) is not None:
            return
    except Exception:                                                    # noqa: BLE001
        pass
    try:
        log = Path(settings.state_dir) / "janitor.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, default=str) + "\n")
    except OSError:
        pass
