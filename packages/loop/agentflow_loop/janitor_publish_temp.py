"""The `publish_temp` janitor kind: leaked rfd-merge-* merge-tree object dirs.

rfd_publish's dry-run merge-tree (and stale.behind_and_conflicts) mkdtemp a
GIT_OBJECT_DIRECTORY NEXT TO the repo, so a leak lands directly under the
workspace root - 692 of them by 2026-11-12 (rfd_scratch now removes the dir in
a finally; this kind clears what already leaked and what a crash still leaves).

Direct children of settings.workspace only, name starting rfd-merge- (the
writer's SCRATCH_PREFIX, case-insensitive), a real directory (never a link). The
name alone never proves scratch: a dir holding .git, package.json or pyproject.toml,
or anything but git object storage (info/, pack/, 2-hex fan-out dirs, *.pack/*.idx,
38-hex loose objects), is only reported (out["reported"]), never reaped.
Kept in out["skipped"]: younger than min_age_hours (default 6; newest mtime of the
dir and its immediate children), a *.lock entry, a sibling `<name>.janitor.json`
marker whose pid is alive, or a process whose command line names the dir. The real
guards are age plus the lock/marker checks: merge-tree gets the dir through the
GIT_OBJECT_DIRECTORY env, not its command line, so the process-name check is only a
best-effort extra (an unreadable process table still fails closed - the table is read
once per pass, not per dir).
An EMPTY aged dir is rmdir'd directly; a non-empty one is quarantined through
janitor._reap (trash/<date>/, 7-day purge, max_per_pass / max_bytes caps,
dry-run). Default ON ([janitor.kinds] publish_temp = false opts out); the
whole janitor still needs [janitor] enabled.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import janitor, janitor_budget
from agentflow_loop.janitor_worktree_proofs import is_link
from agentflow_loop.rfd_scratch import SCRATCH_PREFIX

KIND = "publish_temp"
DEFAULT_MIN_AGE_HOURS = 6.0
_REPO_MARKERS = (".git", "package.json", "pyproject.toml")   # a real project, never scratch
_FANOUT = re.compile(r"[0-9a-fA-F]{2}")      # a loose object's fan-out dir
_LOOSE = re.compile(r"[0-9a-fA-F]{38}")      # a loose object file's name


def _min_age_hours(settings) -> float:
    """[janitor.publish_temp] min_age_hours - permissive dict like every kind."""
    raw = getattr(settings, "janitor", None) or {}
    sec = (raw.get if isinstance(raw, dict) else (lambda k, d=None: getattr(raw, k, d)))(KIND, {})
    try:
        return float(sec.get("min_age_hours", DEFAULT_MIN_AGE_HOURS)) if isinstance(sec, dict) \
            else DEFAULT_MIN_AGE_HOURS
    except (TypeError, ValueError):
        return DEFAULT_MIN_AGE_HOURS


def _scan(d: Path) -> tuple[float, bool, bool]:
    """(newest mtime, has_entries, has_lock) over the dir and its immediate children.
    A scandir OSError propagates: an unreadable dir is never reaped."""
    newest, entries, lock = d.stat().st_mtime, False, False
    with os.scandir(d) as it:
        for e in it:
            entries = True
            lock = lock or e.name.endswith(".lock")
            try:
                newest = max(newest, e.stat(follow_symlinks=False).st_mtime)
            except OSError:
                pass
    return newest, entries, lock


def _foreign_name(root: Path) -> str | None:
    """First name under `root` that git object storage could not hold, or None.
    Allowed: info/ (any file, e.g. alternates), pack/, 2-hex fan-out dirs, *.pack/*.idx, 38-hex loose objects; a
    link or *.lock anywhere is foreign. An OSError propagates (unreadable = not reaped)."""
    stack = [root]
    while stack:
        cur = stack.pop()
        with os.scandir(cur) as it:
            for e in it:
                name = e.name
                if name.endswith(".lock") or is_link(Path(e.path)):
                    return name
                if e.is_dir(follow_symlinks=False):
                    if name not in ("info", "pack") and not _FANOUT.fullmatch(name):
                        return name
                    stack.append(Path(e.path))
                elif not (e.is_file(follow_symlinks=False)
                          and (cur.name == "info" or name.endswith((".pack", ".idx"))
                               or _LOOSE.fullmatch(name))):
                    return name
    return None


def _keep_reason(d: Path, now, min_age_h: float, seams, procs_seam) -> str | None:
    """None = reapable; else the keep reason. `procs_seam` serves the one-shot table."""
    if is_link(d):
        return "junction/symlink - never touched"
    newest, _entries, lock = _scan(d)
    age_h = (now.timestamp() - newest) / 3600
    if age_h < min_age_h:
        return f"young ({age_h:.1f}h < {min_age_h:g}h)"
    if lock:
        return "*.lock present"
    for m in _REPO_MARKERS:
        if os.path.lexists(d / m):
            return f"holds {m} - a project, not scratch"
    foreign = _foreign_name(d)
    if foreign is not None:
        return f"not scratch-shaped (holds {foreign})"
    marker = janitor._marker_for(d)
    if marker.is_file():                       # same pid-marker contract as verify_dirs
        try:
            data = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict) and isinstance(data.get("pid"), int):
            try:
                if seams.pid_alive(data["pid"]):
                    return f"marker: pid {data['pid']} alive"
            except Exception:                                        # noqa: BLE001
                return "marker pid unreadable"
    in_use = janitor._dir_in_use(d, procs_seam)      # best-effort extra, see module docstring
    if in_use is None:
        return "process list unavailable"
    return "in use" if in_use else None


def publish_temp(settings, now, seams, out, ctx) -> None:
    """One pass over the workspace root: keep, rmdir (empty) or quarantine each leak."""
    workspace = getattr(settings, "workspace", None)
    if not workspace:
        return
    try:
        found = sorted(p for p in Path(workspace).iterdir()
                       if p.name.lower().startswith(SCRATCH_PREFIX) and p.is_dir())
    except OSError as exc:
        out["errors"].append(f"{KIND}: workspace unreadable: {exc}")
        return
    if not found:
        return
    try:
        procs = list(seams.list_processes() or [])
    except Exception:                                                # noqa: BLE001
        procs = []
    procs_seam = SimpleNamespace(list_processes=lambda: procs)       # read once per pass
    min_age_h = _min_age_hours(settings)
    cfg, caps, dry = ctx["cfg"], ctx["caps"], ctx["dry_run"]
    for d in janitor_budget.budgeted_rows(ctx, KIND, found, out):
        try:
            reason = _keep_reason(d, now, min_age_h, seams, procs_seam)
            empty = reason is None and not any(d.iterdir())
        except Exception as exc:                                     # noqa: BLE001
            out["errors"].append(f"{KIND}: {d}: proof failed: {exc}")
            continue
        if reason is not None:
            odd = reason.startswith(("not scratch-shaped", "holds "))
            out["reported" if odd else "skipped"].append(f"{KIND}: {d} - {reason}")
            continue
        if not empty:
            janitor._reap(settings, d, KIND, f"aged {min_age_h:g}h+, unreferenced", now,
                          out, ctx, after=lambda m=janitor._marker_for(d): janitor._unlink(m))
            continue
        if caps["count"] >= cfg["max_per_pass"]:
            out["skipped"].append(f"{KIND}: {d} - max_per_pass reached")
            continue
        if not dry:
            try:
                d.rmdir()                      # only ever removes an empty dir
            except OSError as exc:
                out["errors"].append(f"{KIND}: {d}: rmdir failed: {exc}")
                continue
        caps["count"] += 1
        out["reaped"].append(f"{KIND}: {d} -> {'would remove' if dry else 'removed'} (empty)")
        if ctx["log"]:
            janitor._log(settings, {"kind": KIND, "path": str(d), "proof": "empty",
                                    "dry_run": dry})
