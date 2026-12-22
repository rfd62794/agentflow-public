"""The disk_pressure kind's two cache actions
(Disk_Pressure_Tiers_Janitor_Directive).

`uv_cache_prune` shells `uv cache prune` through the seams' `run` runner -
unreferenced cache entries only, all regenerable on the next resolve. A dry
run never invokes it and reports the measured cache size as would_free.

`temp_task_outputs` ages out `<temp_root>/claude/*/tasks/*.output` captures
past [janitor.disk] temp_output_hours (default 24) through the janitor's own
quarantine + caps - the same per-file posture ledgers_kind uses. The glob
shape itself can never reach a session's scratchpad dir (those live at
claude/*/scratchpad/), and every directory link between temp_root and the
file is checked before the move so a junction under temp can never pull a
delete into a live tree.

Every world touch is a seam: `run(argv, timeout=...)` for the prune,
`uv_cache_dir()` for the measurement, `temp_root()` for the scan. A seams
namespace that omits them fails closed - an absent `run` is an errors line,
never a real subprocess.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

ACTION_UV_PRUNE = "uv_cache_prune"
ACTION_TEMP_OUTPUTS = "temp_task_outputs"

_UV_PRUNE_TIMEOUT_S = 600
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


# --- the default seams (janitor_disk.extra_seams folds these into default_seams) ----


def run_argv(argv, timeout=None):
    """The `run` seam's real form: one captured, windowless subprocess call,
    the same posture janitor._list_processes' PowerShell read uses."""
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                          stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)


def uv_cache_dir_default() -> Path:
    """The `uv_cache_dir` seam's real form: %LOCALAPPDATA%\\uv\\cache."""
    return Path(os.environ.get("LOCALAPPDATA", "")) / "uv" / "cache"


# --- uv_cache_prune ------------------------------------------------------------------


def _cache_bytes(seams, ctx=None, now=None) -> int:
    """The uv cache's size through the ctx-scoped size read: the pass's size
    cache serves it when fresh, the ctx gate bounds the walk it is not."""
    from agentflow_loop import janitor_budget
    fn = getattr(seams, "uv_cache_dir", None)
    if not callable(fn):
        return 0
    try:
        return janitor_budget.dir_bytes(ctx or {}, Path(fn()), now)
    except Exception:                                                    # noqa: BLE001
        return 0


def _returncode(proc) -> int | None:
    rc = getattr(proc, "returncode", None)
    if rc is None and isinstance(proc, (tuple, list)) and proc:
        rc = proc[0]
    try:
        return int(rc)
    except (TypeError, ValueError):
        return None


def uv_cache_prune(settings, now, seams, out, ctx, cfg) -> int:
    """Run `uv cache prune`; return bytes freed (or the measured cache size a
    dry run could free). The venvs themselves are never touched - prune drops
    only entries no environment references."""
    before = _cache_bytes(seams, ctx, now)
    if ctx["dry_run"]:
        return before                          # a preview: the estimate, no call
    run = getattr(seams, "run", None)
    if not callable(run):
        out["errors"].append("disk_pressure: uv_cache_prune: no run seam")
        return 0
    try:
        proc = run(["uv", "cache", "prune"], timeout=_UV_PRUNE_TIMEOUT_S)
    except Exception as exc:                                             # noqa: BLE001
        out["errors"].append(f"disk_pressure: uv_cache_prune: {exc}")
        return 0
    rc = _returncode(proc)
    if rc not in (0, None):
        out["errors"].append(f"disk_pressure: uv_cache_prune: exit {rc}")
    return max(0, before - _cache_bytes(seams, ctx, now))


# --- temp_task_outputs ---------------------------------------------------------------


def _through_link(root: Path, f: Path, is_link) -> bool:
    """True when any directory between `root` and `f` is a junction/symlink -
    the glob follows links when it walks `claude/*`, so each level is proven
    real before the quarantine move; unprovable counts as linked."""
    try:
        rel = f.relative_to(root)
    except ValueError:
        return True                              # not under temp_root: refuse
    node = root
    for part in rel.parts:
        node = node / part
        if node == f:
            break
        if is_link(node):
            return True
    return False


def temp_task_outputs(settings, now, seams, out, ctx, cfg) -> int:
    """Quarantine every `<temp_root>/claude/*/tasks/*.output` older than
    cfg["temp_output_hours"]; return the bytes that moved (or would). Age is
    the whole proof: a task output is a captured log, not live state, and a
    live session's files are younger than the cutoff by definition."""
    from agentflow_loop import janitor
    from agentflow_loop.janitor_worktree_proofs import is_link
    try:
        root = Path(seams.temp_root())
        found = sorted(root.glob("claude/*/tasks/*.output"))
    except Exception as exc:                                             # noqa: BLE001
        out["errors"].append(f"disk_pressure: temp_task_outputs: {exc}")
        return 0
    caps, jcfg, dry = ctx["caps"], ctx["cfg"], ctx["dry_run"]
    cutoff_h = float(cfg["temp_output_hours"])
    freed = 0
    for f in found:
        try:
            if not f.is_file() or is_link(f) or _through_link(root, f, is_link):
                continue
            st = f.stat()
            size, age_h = st.st_size, (now.timestamp() - st.st_mtime) / 3600
        except OSError:
            continue                                 # unreadable: not a candidate
        if age_h < cutoff_h:
            continue                        # young enough to belong to a live task
        if caps["count"] >= jcfg["max_per_pass"]:
            out["skipped"].append(f"disk_pressure: {f} - max_per_pass reached")
            continue
        if caps["bytes"] + size > jcfg["max_bytes_per_pass"]:
            out["skipped"].append(f"disk_pressure: {f} - max_bytes_per_pass reached")
            continue
        dest = janitor._quarantine(settings, f, now, dry_run=dry)
        if not dry and f.exists():
            out["errors"].append(f"disk_pressure: {f}: quarantine move failed")
            continue
        caps["count"] += 1
        caps["bytes"] += size
        freed += size
        proof = f"task output, age {age_h:.1f}h"
        out["reaped"].append(f"disk_pressure: {f} -> {dest} ({proof})")
        if ctx["log"]:
            janitor._log(settings, {"kind": "disk_pressure",
                                    "action": ACTION_TEMP_OUTPUTS,
                                    "path": str(f), "proof": proof,
                                    "quarantined_to": dest, "bytes": size,
                                    "dry_run": dry})
    return freed
