"""The `scratch_dirs` safety gate and the NEVER list (Review_Worktree_Reaper
child 1). A scratch dir is removable only when ALL six proofs hold; the first
failure returns ``(False, reason)``, and nothing here deletes, moves or raises
- an unproven gate keeps the dir. Child 2 glues candidates to it.

Ownership rules run ahead of the proofs: ``agentflow-verify*`` belongs to the
``verify_dirs`` kind, and ``rfd-merge-*`` is report-only unless
``[janitor.scratch] patterns`` matches the name - and even then its age floor
is at least 3 days (time alone never deletes dirty or unpushed work).
"""

from __future__ import annotations

import json
from fnmatch import fnmatch
from pathlib import Path

from agentflow_loop.janitor_scratch_paths import (  # noqa: F401  (re-exported)
    ReposUnavailable, busy_reason, entries, is_never, long_path, never_paths,
    repo_names, resolve_path as _resolve)
from agentflow_loop.janitor_worktree_proofs import is_link, porcelain_junk

RECENT_WRITE_SECONDS = 600
DEFAULT_MIN_AGE_DAYS = 3.0
RFD_MERGE_MIN_AGE_DAYS = 3.0
TERMINAL_STATUSES = ("Done", "Superseded")

#: Top-level entry NAMES that keep a whole dir; the name is the evidence,
#: contents are never read.
_SECRET_PATTERNS = (".env", ".env.*", "secrets.env", "credentials*",
                    "*.pem", "*.key", "*token*", "id_rsa*")


def _scratch_cfg(settings) -> dict:
    """[janitor.scratch] - a permissive raw-dict section, like every kind's cfg."""
    raw = getattr(settings, "janitor", None) or {}
    get = raw.get if isinstance(raw, dict) else (lambda k, d=None: getattr(raw, k, d))
    sec = get("scratch", {})
    sec = sec if isinstance(sec, dict) else {}
    pats = sec.get("patterns", ())
    return {"min_age_days": float(sec.get("min_age_days", DEFAULT_MIN_AGE_DAYS)),
            "patterns": [str(p) for p in pats]
            if isinstance(pats, (list, tuple)) else []}


def _allowed_roots(settings, seams) -> list[Path]:
    """The workspace, the worktrees root and its ``<name>-tmp`` sibling."""
    ws = getattr(settings, "workspace", None)
    roots = [Path(ws)] if ws else []
    try:
        root = Path(seams.worktrees_root())
        roots += [root, root.parent / (root.name + "-tmp")]
    except (AttributeError, TypeError, OSError):
        pass
    return roots


def _proof_location(path, settings, now, seams, cfg) -> "str | None":
    """1 - location: never-paths, allowed roots, protection, secret names."""
    p = _resolve(path)
    if p is None or is_never(path, settings, seams):
        return "never path"
    roots = [r for r in map(_resolve, _allowed_roots(settings, seams))
             if r is not None]
    if p in roots:
        return "allowed root itself"
    if p.parent not in roots:
        return "not a direct child of an allowed root"
    from agentflow_loop import janitor_done_worktrees as jdw
    tail = jdw._repo_tail(path.name)
    try:
        protected = (seams.is_protected(path.name)
                     or bool(tail and seams.is_protected(tail[0])))
    except Exception:                                                # noqa: BLE001
        protected = True                     # the check itself is unproven
    if protected:
        return f"protected repo ({tail[0] if tail else path.name})"
    try:
        names = [e.name for e in entries(path)]
    except OSError:
        return "unreadable"
    if any(fnmatch(n.lower(), pat) for n in names for pat in _SECRET_PATTERNS):
        return "holds secret-named file"     # the name is logged, never content
    return None


def _proof_link(path, settings, now, seams, cfg) -> "str | None":
    """2 - link: the candidate itself is never a junction or symlink."""
    return "link" if is_link(path) else None


def _proof_idle(path, settings, now, seams, cfg) -> "str | None":
    """3 - idle: no live/unverifiable marker pid, no naming process, no write
    in the last 10 minutes, no open handle in the tree."""
    from agentflow_loop import janitor, janitor_worktrees
    try:
        data = json.loads(janitor._marker_for(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None                     # absent or unreadable: proves nothing
    if isinstance(data, dict) and isinstance(data.get("pid"), int):
        try:
            alive = seams.pid_alive(data["pid"])
        except Exception:                                            # noqa: BLE001
            alive = True               # absent or raising pid_alive: fail closed
        if alive:
            return "marker pid alive"          # a live-pid marker always keeps
    try:
        procs = list(seams.list_processes() or [])
    except Exception:                                                # noqa: BLE001
        procs = []
    if not procs:
        return "process list unavailable"
    if janitor_worktrees._holders(path, procs):
        return "in use"
    # Top two levels: children and grandchildren; links stat'd, never descended.
    cutoff = now.timestamp() - RECENT_WRITE_SECONDS
    try:
        if path.stat().st_mtime >= cutoff:
            return "recent write"
        frontier = entries(path)
    except OSError:
        return "recent-write scan unreadable"
    for _level in range(2):
        deeper = []
        for e in frontier:
            try:
                if e.stat(follow_symlinks=False).st_mtime >= cutoff:
                    return "recent write"
                if e.is_dir(follow_symlinks=False) and not is_link(Path(e.path)):
                    deeper.extend(entries(e.path))
            except OSError:
                return "recent-write scan unreadable"
        frontier = deeper
    return busy_reason(path)          # last: it walks the whole tree


def _proof_unclaimed(path, settings, now, seams, cfg) -> "str | None":
    """4 - unclaimed: a ``<repo>--<slug>`` row is Done/Superseded or absent.
    Deliberately no agent-lease proof: leases hold an agent type and a slug,
    never a filesystem path."""
    from agentflow_loop import janitor_done_worktrees as jdw
    tail = jdw._repo_tail(path.name)
    if tail is None:
        return None                                    # not a dispatch name
    d, status, why = jdw._find_row(settings, tail)
    if d is None:
        return None if why == "no matching directive row" else f"row {why}"
    return None if status in TERMINAL_STATUSES else f"row {status or '(no status)'}"


def _proof_git(path, settings, now, seams, cfg) -> "str | None":
    """5 - git: a ``.git``-holding dir must be clean after IGNORE_JUNK with HEAD
    on a remote branch; a plain non-git dir skips this proof only."""
    git = getattr(seams, "git", None)
    try:
        if not (path / ".git").exists():
            return None                             # a plain dir skips this proof
        code, status = git(path, "status", "--porcelain", "--branch", "--ignored")
        if code != 0:
            return "git unreadable"
        body = "\n".join(x for x in str(status).splitlines()
                         if not x.startswith("##"))
        junk = porcelain_junk(body)
        if junk is not None:
            return junk                       # "dirty" or "ignored file (<name>)"
        code, branches = git(path, "branch", "-r", "--contains", "HEAD")
    except Exception:                                                # noqa: BLE001
        return "git unreadable"                 # absent seam counts as unreadable
    if code != 0:
        return "git unreadable"
    return None if str(branches).strip() else "unpushed (HEAD on no remote)"


def _proof_old(path, settings, now, seams, cfg) -> "str | None":
    """6 - old: newest mtime among the dir and its children >= min_age_days."""
    try:
        newest = max([path.stat().st_mtime,
                      *(e.stat(follow_symlinks=False).st_mtime
                        for e in entries(path))], default=0.0)
    except OSError:
        return "age unreadable"
    floor = float(cfg["min_age_days"])
    age_d = (now.timestamp() - newest) / 86400
    return None if age_d >= floor else f"too young ({age_d:.1f}d < {floor:g}d)"


_PROOFS = (_proof_location, _proof_link, _proof_idle,
           _proof_unclaimed, _proof_git, _proof_old)


def evaluate(candidate, settings, now, seams) -> tuple[bool, str]:
    """(ok, reason): all six proofs must hold; first failure wins, never raises."""
    try:
        raw = Path(candidate["path"] if isinstance(candidate, dict)
                   else getattr(candidate, "path"))
        # Name rules and every proof run on the resolved LONG path, so an 8.3
        # short name cannot dodge them; a link keeps its own spelling (proof 2
        # must see the link, not its target).
        path = raw if is_link(raw) else long_path(raw)
        if path is None:
            return False, "path unresolvable"
        name = path.name.lower()
        # The live checkout is a never-path whatever it is called: verify runs
        # the suite from an `agentflow-verify-*` tree, and the name rule below
        # must not answer for it first.
        from agentflow_loop import config
        if _resolve(path) == _resolve(Path(config.REPO_ROOT)):
            return False, "never path"
        if name.startswith("agentflow-verify"):
            return False, "owned by verify_dirs"
        try:
            repo_names(seams)             # unknown live checkouts: fail closed
        except ReposUnavailable as exc:
            return False, str(exc)
        cfg = _scratch_cfg(settings)
        if name.startswith("rfd-merge-"):
            if not any(fnmatch(name, str(p).lower()) for p in cfg["patterns"]):
                return False, "no owning kind; report-only"
            cfg["min_age_days"] = max(cfg["min_age_days"], RFD_MERGE_MIN_AGE_DAYS)
        for proof in _PROOFS:
            reason = proof(path, settings, now, seams, cfg)
            if reason:
                return False, reason
        return True, "all proofs pass"
    except Exception as exc:                                     # noqa: BLE001
        return False, f"gate error: {exc}"
