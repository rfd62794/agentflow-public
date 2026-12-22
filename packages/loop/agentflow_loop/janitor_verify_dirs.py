"""The `verify_dirs` janitor kind: verify.py's leaked agentflow-verify-* temp
dirs - marker-proven dead at any age, or markerless past the
verify_min_age_hours floor with no live process still naming the dir.

Split out of janitor.py for the 600-line ratchet (the janitor_quarantine
pattern); janitor.py re-exports `_marker_for`, `_dir_in_use`, `_KEEP_REASONS`,
`_verify_dir_proof` and `_verify_dirs` so every `janitor._*` call site - and
janitor_disk's `janitor._verify_dirs` monkeypatch - is unchanged. Nothing
here imports janitor at module level: the shared helpers come through
janitor_quarantine, the same cycle-free pattern the kind modules use.

Janitor_Pass_Respects_Budget: the markerless-age leg's "does a live process
name this dir" reads one process table per pass, lazily on the first dir
that needs it (`procs_seam`), instead of a PowerShell spawn per row.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import janitor_budget, janitor_quarantine

VERIFY_DIR_MIN_AGE_HOURS = 6

# _verify_dir_proof values that mean "keep it, and say why" rather than "reap": the
# caller reports each in out["skipped"] with the value as the reason. None stays the
# silent keep it always was.
_KEEP_REASONS = ("in use", "process list unavailable")


def _marker_for(d: Path) -> Path:
    return d.with_name(d.name + ".janitor.json")


def _dir_in_use(path: Path, seams) -> bool | None:
    """True when some process's command line names `path` (or a child of it) - the
    liveness backstop for a verify dir that has no marker (the marker write failed,
    verify.py's own `except OSError: pass`) or whose marker could not be parsed.
    Compares resolved, normalized path strings (case-insensitive on Windows) so a
    process invoked with a different slash style or short/relative form still matches
    where it reasonably can; a resolve failure (path already gone) is never a match.
    Returns None when the process table is unreadable - `list_processes` raising or
    returning []. On Windows a readable table is never empty, so an empty one means
    the read failed, and the caller must fail closed (keep the dir): age alone is
    not proof of death when nothing could have checked for a live owner."""
    try:
        needle = str(path.resolve()).lower()
    except OSError:
        return False
    try:
        procs = seams.list_processes()
    except Exception:                                                # noqa: BLE001
        procs = None
    if not procs:
        return None                 # unreadable table: cannot prove it is unused
    for p in procs:
        cmdline = str(p.get("cmdline") or "").lower()
        if cmdline and needle in cmdline:
            return True
    return False


def _verify_dir_proof(d: Path, now: datetime, seams, ctx=None,
                      procs_seam=None) -> str | None:
    """Why this agentflow-verify-* temp dir is provably dead, or a keep-it outcome:
    None = not provably dead (the silent keep it always was); a _KEEP_REASONS value =
    kept but worth reporting - "in use" when a live process's command line still names
    the dir, "process list unavailable" when the markerless age rule wanted to reap
    but no process table could be read to check for an owner (fail closed: age alone
    is never proof). Anything else is the proof string to reap on.
    ctx["verify_min_age_hours"] lowers the markerless age floor for the
    disk_pressure kind's aggressive tier; absent ctx keeps VERIFY_DIR_MIN_AGE_HOURS.
    `procs_seam` is the pass's once-read process-table snapshot (see
    _verify_dirs); absent means _dir_in_use reads the seam itself, the
    pre-snapshot per-dir contract."""
    d = Path(d)
    data = None
    marker = _marker_for(d)
    if marker.is_file():
        try:
            data = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None                 # unreadable marker: fall back to the age rule
    if isinstance(data, dict) and isinstance(data.get("pid"), int):
        try:
            if seams.pid_alive(data["pid"]):
                return None             # a live verify owns it - never a candidate
        except Exception:                                              # noqa: BLE001
            return None                 # pid unreadable: the proof is unproven, keep it
        return f"marker: pid {data['pid']} dead"
    age_h = janitor_quarantine._age_hours(d, now)
    min_age_h = (ctx or {}).get("verify_min_age_hours", VERIFY_DIR_MIN_AGE_HOURS)
    if age_h is not None and age_h >= min_age_h:
        in_use = _dir_in_use(d, procs_seam or seams)
        if in_use is None:
            return "process list unavailable"   # fail closed - age alone is not proof
        if in_use:
            return "in use"                     # a live process names it: not dead yet
        return f"no marker: age {age_h:.1f}h"
    return None


def _verify_dirs(settings, now, seams, out, ctx) -> None:
    """verify.py's leaked temp dirs: marker-proven dead at any age, or markerless and
    older than ctx's verify_min_age_hours floor (VERIFY_DIR_MIN_AGE_HOURS when the
    caller sets none) with no live process still naming the dir
    (dirs from before markers existed, or whose marker write failed).

    Roots: the temp root, plus the workspace and the dispatch worktrees root -
    verify trees are mkdtemp'd next to the repo under check (a git subprocess
    must never cross between pytest's basetemp and TMPDIR), so a leak now lands
    beside the checkout. An extra root that cannot be listed narrows the sweep,
    it never blocks it."""
    try:
        root = Path(seams.temp_root())
        found = sorted(p for p in root.glob("agentflow-verify-*") if p.is_dir())
    except OSError as exc:
        out["errors"].append(f"verify_dirs: temp root unreadable: {exc}")
        return
    extra_roots = []
    workspace = getattr(settings, "workspace", None)
    if workspace:
        extra_roots.append(Path(workspace))
    worktrees_root = getattr(seams, "worktrees_root", None)
    if callable(worktrees_root):
        try:
            extra_roots.append(Path(worktrees_root()))
        except Exception:                                        # noqa: BLE001
            pass
    for extra in extra_roots:
        try:
            found.extend(p for p in extra.glob("agentflow-verify-*") if p.is_dir())
        except OSError:
            pass
    found = sorted(set(found))
    # The markerless-age leg's "does a live process name this dir" reads one
    # process table per pass, lazily on the first dir that needs it (the
    # publish_temp pattern): a PowerShell spawn per row was a pass-time leak,
    # and the snapshot keeps the rows consistent with each other. A failed
    # read caches the empty table, so _dir_in_use still fails closed.
    procs_cache = {}

    def _procs():
        if "table" not in procs_cache:
            try:
                procs_cache["table"] = seams.list_processes()
            except Exception:                                    # noqa: BLE001
                procs_cache["table"] = []
        return procs_cache["table"]

    procs_seam = SimpleNamespace(list_processes=_procs)
    for d in janitor_budget.budgeted_rows(ctx, "verify_dirs", found, out):
        try:
            proof = _verify_dir_proof(d, now, seams, ctx, procs_seam)
        except Exception as exc:                                     # noqa: BLE001
            out["errors"].append(f"verify_dirs: {d}: proof failed: {exc}")
            continue
        if proof is None:
            continue
        if proof in _KEEP_REASONS:
            out["skipped"].append(f"verify_dirs: {d} - {proof}")
            continue
        marker = _marker_for(d)
        # TODO(2026-11-11 note): agentflow-verify-* venvs are the trash dirs that
        # cost ~40min/tick to purge (~90k files each). They enter trash through
        # the same _reap -> _quarantine path as every other kind, so excluding
        # them from retention means either skipping quarantine for this kind
        # (loses the recoverable-move property) or teaching purge_trash to
        # delete verify children eagerly - both invasive enough to defer. The
        # rename-aside + attempt-cap purge in janitor_trash.purge_trash bounds
        # the cost instead.
        janitor_quarantine._reap(
            settings, d, "verify_dirs", proof, now, out, ctx,
            after=lambda m=marker: janitor_quarantine._unlink(m))
