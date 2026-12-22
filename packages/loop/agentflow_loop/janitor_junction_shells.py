"""The `junction_shells` janitor kind: reap proven-dead worktree shells -
the dirs a killed `git worktree remove` or dead dispatch leaves behind, with
no `.git` entry of any kind and owned by nothing
(Janitor_Junction_Shell_Reaper_Directive.md).

done_worktrees and review_worktrees already report these as "no .git file -
junction shell or plain dir" and stop there; nothing ever reaped them, and on
the Tower they accumulated to ~473 MB each. This kind reaps one ONLY when
every proof holds, each failing closed (unreadable, unparsable or ambiguous
means NOT reapable):

    not a link, a real direct child of the worktrees root, named
    <repo>--<slug> whose owning repo exists, is a git repo and is not
    protected; absent from the owner's `git worktree list`; no directive row
    in In progress / Review / Approved; no process naming it; older than
    min_age_minutes; and quiet - no file under it touched inside recent_hours,
    measured by a walk that never descends into a link.

The reap is quarantine-by-rename through janitor._reap, which unlinks
junction/symlink children first - never a recursive delete - so a
node_modules/.venv junction into a LIVE directory survives whole. Every other
outcome is a line: `reported` for a failed proof (a human should look),
`skipped` for a transient one (young, in use, unreadable reads, caps).
"""

from __future__ import annotations

import os
from pathlib import Path

from agentflow_loop import (
    janitor, janitor_budget, janitor_done_worktrees as jdw,
    janitor_review_worktrees as jrw, janitor_worktrees,
)
from agentflow_loop.janitor_worktree_proofs import is_link

KIND = "junction_shells"

DEFAULT_MIN_AGE_MINUTES = 120
DEFAULT_RECENT_HOURS = 24
#: Queue-row statuses that mean something still owns the shell.
_LIVE_ROW_STATUSES = ("in progress", "review", "approved")


def _kind_cfg(settings) -> dict:
    """[janitor.junction_shells] - plain permissive dict, like _kind_cfg."""
    raw = getattr(settings, "janitor", None) or {}
    get = raw.get if isinstance(raw, dict) else (lambda k, d=None: getattr(raw, k, d))
    sec = get(KIND, {})
    sec = sec if isinstance(sec, dict) else {}
    return {"min_age_minutes": float(sec.get("min_age_minutes", DEFAULT_MIN_AGE_MINUTES)),
            "recent_hours": float(sec.get("recent_hours", DEFAULT_RECENT_HOURS))}


def _norm(path) -> str:
    """Resolved, lowercased, separator-normalised path string - the comparison
    form for `worktree <path>` lines, which git may spell with either slash."""
    try:
        s = str(Path(path).resolve())
    except (OSError, RuntimeError):
        s = str(path)
    return s.replace("/", "\\").lower()


def _registered(owner: Path, shell: Path, seams) -> bool | None:
    """True when the owner's `git worktree list --porcelain` names this shell;
    None when the list cannot be read (nonzero exit or a seam that raised -
    both fail closed)."""
    try:
        code, out = seams.git(owner, "worktree", "list", "--porcelain")
    except Exception:                                                # noqa: BLE001
        return None
    if code != 0:
        return None
    want = _norm(shell)
    for line in out.splitlines():
        if line.startswith("worktree ") and _norm(line[9:].strip().strip('"')) == want:
            return True
    return False


def _quiet(path: Path, now, recent_hours: float):
    """None when provably quiet; else ("skipped"|"reported", reason). A file
    touched inside the window is transient; an unstat-able file or an
    unlistable dir is reported. Link entries are pruned from dirnames and
    skipped among filenames - never descended into, never stat'd through."""
    cutoff = now.timestamp() - recent_hours * 3600
    failures: list[OSError] = []
    for dirpath, dirnames, filenames in os.walk(
            path, topdown=True, onerror=failures.append, followlinks=False):
        dirnames[:] = [d for d in dirnames if not is_link(Path(dirpath) / d)]
        for name in filenames:
            p = Path(dirpath) / name
            if is_link(p):
                continue                         # link entries are not counted
            try:
                mtime = p.stat().st_mtime
            except OSError:
                return "reported", f"unstat-able file ({name})"
            if mtime >= cutoff:
                age_h = (now.timestamp() - mtime) / 3600
                return "skipped", f"file activity {age_h:.1f}h ago ({name})"
    if failures:
        return "reported", f"unreadable dir ({failures[0]})"
    return None


def _classify(settings, path: Path, root: Path, cfg: dict, now, seams, procs):
    """(cls, reason) - cls is "reapable" | "reported" | "skipped" | None.
    None = not this kind's business (a .git-carrying entry: a sibling kind owns
    it); the pass emits no line for it. Every proof fails closed."""
    if is_link(path):
        return "reported", "junction/symlink - never deleted"
    if (path / ".git").exists():
        return None, ""
    if not jrw._inside(path, root):
        return "reported", "outside worktrees root"
    tail = jdw._repo_tail(path.name)
    if tail is None:
        return "reported", "not a <repo>--<slug> name"
    repo, _slug = tail
    owner = Path(settings.workspace) / repo
    if not owner.is_dir():
        return "reported", f"owning repo {repo} not found"
    if not (owner / ".git").exists():
        return "reported", f"owning repo {repo} is not a git repo"
    if seams.is_protected(repo):
        return "reported", f"protected repo ({repo})"
    reg = _registered(owner, path, seams)
    if reg is None:
        return "skipped", "git worktree list unreadable"
    if reg:
        return "reported", "registered in git worktree list"
    d, status, why = jdw._find_row(settings, tail)
    row_note = "no row"
    if d is None:
        if why != "no matching directive row":
            return "reported", why               # ambiguous match / row unreadable
    elif status.strip().lower() in _LIVE_ROW_STATUSES:
        return "reported", f"row {status}"
    else:
        row_note = f"row {status or '(no status)'}"
    if procs is None:
        return "skipped", "process list unavailable"
    if janitor_worktrees._holders(path, procs):
        return "skipped", "in use"
    age = jdw._age_minutes(path, now)
    if age is None:
        return "reported", "unstat-able"
    if age < cfg["min_age_minutes"]:
        return "skipped", f"young ({age:.0f}m < {cfg['min_age_minutes']:.0f}m)"
    busy = _quiet(path, now, cfg["recent_hours"])
    if busy is not None:
        return busy
    proof = (f"no .git, unregistered, {row_note}, no process, "
             f"age {age:.0f}m, quiet {cfg['recent_hours']:.0f}h")
    return "reapable", proof


def junction_shells(settings, now, seams, out, ctx) -> None:
    """One pass over both roots: prove each no-.git shell dead, quarantine the
    proven ones through janitor._reap (which unlinks links first), report the
    rest with reasons - never a recursive delete."""
    cfg = _kind_cfg(settings)
    try:
        root = Path(seams.worktrees_root())
        roots = [r for r in (root, root.parent / (root.name + "-tmp")) if r.is_dir()]
    except (TypeError, OSError, AttributeError):
        roots = []
    if not roots:
        out["skipped"].append(f"{KIND}: worktrees root unreadable")
        return
    try:
        procs = list(seams.list_processes() or []) or None   # empty = unreadable
    except Exception:                                        # noqa: BLE001
        procs = None
    # The two roots flatten into one row list so the budget cursor names a
    # single deterministic ordering: (root, path) pairs, sorted inside each root.
    rows = []
    for root in roots:
        if is_link(root):
            out["errors"].append(f"{KIND}: {root}: worktrees root is a link - skipped")
            continue
        try:
            rows += [(root, p) for p in sorted(p for p in root.iterdir() if p.is_dir())]
        except OSError as exc:
            out["errors"].append(f"{KIND}: {root}: {exc}")
            continue
    for root, path in janitor_budget.budgeted_rows(ctx, KIND, rows, out):
        if jdw._is_infra(path):
            continue                       # _-prefixed dirs and prewarm slots
        try:
            cls, reason = _classify(settings, path, root, cfg, now, seams, procs)
        except Exception as exc:                             # noqa: BLE001
            out["errors"].append(f"{KIND}: {path}: classify failed: {exc}")
            continue
        if cls is None:
            continue            # a .git-carrying entry: a sibling kind owns it
        if cls != "reapable":
            bucket = "skipped" if cls == "skipped" else "reported"
            out[bucket].append(f"{KIND}: {path} - {reason}")
            continue
        janitor._reap(settings, path, KIND, reason, now, out, ctx)
