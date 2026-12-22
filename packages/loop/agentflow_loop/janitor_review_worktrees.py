"""The `review_worktrees` janitor kind: reap hand-made review/fix/resync
worktrees once the PR they were made for merges or closes
(Review_Worktree_Reaper_Directive.md).

done_worktrees proves death from a queue row; these trees have none - the name
IS the row (review_worktree_names.parse, docs/review-worktrees.md). The one new
proof is the PR's own state: `gh pr view <N>` for a numbered name, or "HEAD's
remote branch is merged into the default branch" for a branch-tied one
(-premerge/-merge/-resync/-review). An OPEN PR - or an unproven branch - is
reaped only past max_age_hours, and only when every safety leg still passes:
time never authorizes deleting dirty or unpushed work, and an unreadable
gh/remote read fails closed (keep).
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from agentflow_loop import (
    janitor, janitor_budget, janitor_done_worktrees as jdw, janitor_winrm,
    janitor_worktrees,
)
from agentflow_loop.janitor_worktree_proofs import (
    IGNORE_JUNK, busy_blockers, busy_hit, is_link, porcelain_junk,
)
from agentflow_loop.review_worktree_names import parse

KIND = "review_worktrees"

DEFAULT_MIN_AGE_MINUTES = 60
DEFAULT_MAX_AGE_HOURS = 72
DEFAULT_MAX_BUSY_RETRIES = 6
_TERMINAL_PR_STATES = ("MERGED", "CLOSED")
_REMOTE_DEFAULTS = ("origin/HEAD", "origin/main", "origin/master")


def _kind_cfg(settings) -> dict:
    """[janitor.review_worktrees] - plain permissive dict, like _kind_cfg."""
    raw = getattr(settings, "janitor", None) or {}
    get = raw.get if isinstance(raw, dict) else (lambda k, d=None: getattr(raw, k, d))
    sec = get(KIND, {})
    sec = sec if isinstance(sec, dict) else {}
    return {"min_age_minutes": float(sec.get("min_age_minutes", DEFAULT_MIN_AGE_MINUTES)),
            "max_age_hours": float(sec.get("max_age_hours", DEFAULT_MAX_AGE_HOURS)),
            "max_busy_retries": int(sec.get("max_busy_retries", DEFAULT_MAX_BUSY_RETRIES))}


# --- the PR-state proofs -------------------------------------------------------------


def _gh(repo, *args, timeout: float = 120.0) -> tuple[int, str]:
    """draft_claims._gh's shape: gh run inside the repo dir. `timeout` bounds
    the call; the pass's GatedSeam wrap clamps it to the gate's remaining
    seconds (Janitor_Pass_Respects_Budget: an ungated 120 s gh per row was
    the pass overrun)."""
    try:
        r = subprocess.run(["gh", *args], cwd=str(repo), capture_output=True, text=True,
                           timeout=timeout, stdin=subprocess.DEVNULL,
                           creationflags=subprocess.CREATE_NO_WINDOW
                           if os.name == "nt" else 0)
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""
    return r.returncode, (r.stdout + r.stderr).strip()


def pr_state(repo_path, pr: int, seams=None) -> str | None:
    """MERGED|CLOSED|OPEN for `gh pr view <N>`; None = fail closed (keep).
    Tests inject seams.gh - never real gh."""
    gh = getattr(seams, "gh", None)
    gh = gh if callable(gh) else _gh
    code, out = gh(Path(repo_path), "pr", "view", str(pr),
                   "--json", "state", "-q", ".state")
    if code != 0 or not out:
        return None
    state = out.splitlines()[0].strip().upper()
    return state if state in _TERMINAL_PR_STATES + ("OPEN",) else None


def _remote_branches(path: Path, git) -> list | None:
    """Remote refs containing HEAD; None on error."""
    code, out = git(path, "branch", "-r", "--contains", "HEAD")
    if code != 0:
        return None
    rows = [b.strip().lstrip("* ").strip() for b in out.splitlines()]
    return [b for b in rows if b and "->" not in b]


def _pushed(path: Path, git) -> bool | None:
    """True when HEAD is contained in a remote branch (a detached review tree
    has no upstream to compare against); None = fail closed."""
    branches = _remote_branches(path, git)
    if not branches:
        return branches                    # [] = on no remote; None = unreadable
    return git(path, "merge-base", "--is-ancestor", "HEAD", branches[0])[0] == 0


def _branch_merged(path: Path, git) -> bool | None:
    """The no-PR-number proof: HEAD's tip is in the default branch (a remote
    branch containing it is merged). False when not; None = fail closed."""
    if _remote_branches(path, git) is None:
        return None
    return any(git(path, "merge-base", "--is-ancestor", "HEAD", d)[0] == 0
               for d in _REMOTE_DEFAULTS)


def _orphan_content(path: Path) -> str | None:
    """None only when the folder PROVABLY holds nothing but the `.git` file and
    top-level known-junk dirs (porcelain_junk's IGNORE_JUNK set). An orphan has no
    git dir to ask `status`, so any other entry - or any read error - is treated
    as possible user work: the reason string, and the folder is report-only."""
    try:
        for e in os.scandir(path):
            if e.name == ".git":
                if not e.is_file(follow_symlinks=False):
                    return ".git is not a file"
            elif e.name in IGNORE_JUNK and (e.is_dir(follow_symlinks=False)
                                            or is_link(Path(e.path))):
                continue
            else:
                return f"holds {e.name[:60]}"
    except OSError as exc:
        return f"unreadable ({exc})"
    return None


def _branch_pr_record(path: Path, git, gh, repo) -> str | None:
    """Branch-only names carry no PR number, and 'HEAD is an ancestor of main'
    is also true of an idle interactive session's detached tree. Demand a PR
    record for the tree's branch (local branch, else the non-default remote
    branches containing HEAD): at least one record and none OPEN. None = proven;
    else the keep reason. Any gh/git error fails closed."""
    code, head = git(path, "rev-parse", "--abbrev-ref", "HEAD")
    names = [head.strip()] if code == 0 and head.strip() not in ("", "HEAD") else []
    if not names:
        remotes = _remote_branches(path, git)
        names = [b.split("/", 1)[-1] for b in remotes or [] if b not in _REMOTE_DEFAULTS]
    if not names:
        return "branch-only tree: no branch to find a PR record for"
    for name in sorted(set(names)):
        code, out = gh(Path(repo), "pr", "list", "--head", name, "--state", "all",
                       "--json", "state", "-q", ".[].state")
        states = [x.strip().upper() for x in out.splitlines() if x.strip()]
        if code != 0 or not states:
            return f"branch-only tree: no PR record for {name}"
        if any(x not in _TERMINAL_PR_STATES for x in states):
            return f"branch-only tree: PR for {name} is not closed/merged"
    return None


def _inside(path: Path, root: Path) -> bool:
    """path is a real direct child of root (both resolved): the reap target is
    never reached through a link or outside the worktrees root."""
    try:
        return path.resolve().parent == root.resolve()
    except (OSError, RuntimeError):
        return False


def _classify(settings, path: Path, parsed: dict, cfg: dict, now, seams, procs) -> dict:
    """{class, path, bytes, pr, state, reason, repo_root, orphan} - class is
    reapable | keep | reported; bytes is filled later."""
    info = {"class": "keep", "path": str(path), "bytes": None, "pr": parsed["pr"],
            "state": "", "reason": "", "repo_root": None, "orphan": False}

    def out(cls: str, reason: str):
        info["class"], info["reason"] = cls, reason
        return info

    if is_link(path):
        return out("reported", "junction/symlink - never deleted")
    if not (path / ".git").is_file():   # is_file() is False on OSError too
        return out("reported", "no .git file - junction shell or plain dir")
    admin = jdw._gitdir_of(path / ".git")
    if admin is None:
        return out("reported", ".git file unreadable")
    orphan = info["orphan"] = not admin.is_dir()
    cls_fail = "reported" if orphan else "keep"  # orphan failures surface; keep anyway
    repo = parsed["repo"]
    repo_root = jdw._repo_root_of(admin) or Path(settings.workspace) / repo
    info["repo_root"] = str(repo_root)
    if seams.is_protected(repo) or seams.is_protected(repo_root.name):
        return out(cls_fail, f"protected repo ({repo})")
    age_m = jdw._age_minutes(path, now)
    if age_m is None:
        return out(cls_fail, "unstat-able")
    if age_m < cfg["min_age_minutes"]:
        return out(cls_fail, f"young ({age_m:.0f}m < {cfg['min_age_minutes']:.0f}m)")
    if procs is None:
        return out(cls_fail, "process list unavailable")
    if janitor_worktrees._holders(path, procs):
        return out(cls_fail, "in use")
    age_h, stale = age_m / 60, age_m / 60 >= cfg["max_age_hours"]
    pr, state, terminal = parsed["pr"], None, False
    if pr is not None:
        state = pr_state(repo_root if repo_root.is_dir() else path, pr, seams)
        info["state"] = state or ""
        if state is None:
            return out(cls_fail, f"pr {pr}: gh state unreadable")
        terminal = state in _TERMINAL_PR_STATES
    elif not orphan:
        merged = _branch_merged(path, seams.git)
        state = info["state"] = ("MERGED" if merged else
                                 "" if merged is None else "OPEN")
        if merged is None:
            return out(cls_fail, "branch merge state unreadable")
        terminal = merged      # orphan with no pr: no git dir left, time only
    if not terminal and not stale:
        tag = f"pr {pr} {state}" if pr is not None else "branch not merged"
        return out(cls_fail, f"{tag}, age {age_h:.1f}h < {cfg['max_age_hours']:.0f}h")
    if not orphan and pr is None:
        gh = getattr(seams, "gh", None)
        no_record = _branch_pr_record(path, seams.git, gh if callable(gh) else _gh,
                                      repo_root if repo_root.is_dir() else path)
        if no_record:
            return out("keep", no_record)
    if orphan:
        if pr is None:
            return out("reported", "orphan folder, branch-only name: no PR record")
        content = _orphan_content(path)
        if content:
            return out("reported", f"orphan folder {content} - report only")
        why = (f"orphan folder, pr {pr} {state}" if pr is not None
               else "orphan folder, branch merged" if terminal
               else f"orphan folder, age {age_h:.0f}h")
        return out("reapable", f"{why}, age {age_m:.0f}m")
    code, st = seams.git(path, "status", "--porcelain", "--ignored")
    junk = None if code != 0 else porcelain_junk(st)
    if code != 0 or junk is not None:
        return out("keep", "git unreadable" if code != 0 else junk)
    pushed = _pushed(path, seams.git)
    if pushed is not True:
        return out("keep", "remote state unreadable" if pushed is None
                   else "unpushed (HEAD on no remote)")
    why = (f"pr {pr} {state}" if pr is not None else "branch merged into default") \
        if terminal else f"age {age_h:.0f}h >= {cfg['max_age_hours']:.0f}h"
    return out("reapable", f"{why}, clean, pushed, age {age_m:.0f}m")


def review_worktrees(settings, now, seams, out, ctx) -> None:
    """One pass over both roots: classify every parsing folder, real-delete the
    reapable ones, report the rest with reasons, prune each touched repo once."""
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
        procs = list(seams.list_processes() or []) or None  # empty = unreadable
    except Exception:                                                # noqa: BLE001
        procs = None
    dry, caps = ctx["dry_run"], ctx["caps"]
    candidates, prune_repos = out.setdefault("candidates", []), set()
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
        if jdw._is_infra(path) or (parsed := parse(path.name)) is None:
            continue   # dispatch trees are done_worktrees'; infra dirs are silent
        try:
            info = _classify(settings, path, parsed, cfg, now, seams, procs)
        except Exception as exc:                             # noqa: BLE001
            out["errors"].append(f"{KIND}: {path}: classify failed: {exc}")
            continue
        if info["class"] == "reapable" and not _inside(path, root):
            info["class"], info["reason"] = "reported", "outside worktrees root"
        if info["class"] in ("reapable", "reported"):
            info["bytes"] = janitor_budget.dir_bytes(ctx, path, now)
        candidates.append(info)
        if ctx["log"]:
            entry = {"kind": KIND, "path": str(path), "pr": info["pr"],
                     "state": info["state"], "class": info["class"],
                     "reason": info["reason"], "bytes": info["bytes"],
                     "dry_run": dry}
            janitor._log_row(settings, entry, ctx, now=now)
        if info["class"] != "reapable":
            line = f"{KIND}: {info['path']} - {info['reason']}"
            out["skipped" if info["class"] == "keep" else "reported"].append(line)
            continue
        if caps["count"] >= ctx["cfg"]["max_per_pass"]:
            info["class"], info["reason"] = "keep", "max_per_pass reached"
            out["skipped"].append(f"{KIND}: {info['path']} - {info['reason']}")
            continue
        if not dry:
            try:
                if path.exists():                # links first: git refuses a dir
                    janitor._unlink_links(       # still holding junctions
                        path, alive=janitor_budget.alive_of(ctx))
                if not info["orphan"] and info["repo_root"]:
                    code, msg = seams.git(Path(info["repo_root"]), "worktree",
                                          "remove", "--force", str(path))
                    prune_repos.add(info["repo_root"])
                    if code != 0 and path.exists() and                                 "not a working tree" not in msg.lower():
                        out["errors"].append(f"{KIND}: {path}: git worktree "
                                             f"remove refused ({code}): {msg[:200]}")
                        continue          # locked / refused: KEEP, never rmtree
                if path.exists():            # leftover shell; proofs passed above
                    janitor_winrm.rmtree(path,
                                         alive=janitor_budget.alive_of(ctx))
            except Exception as exc:                         # noqa: BLE001
                out["errors"].append(f"{KIND}: {path}: reap failed: {exc}")
                continue
        if not dry and path.exists():
            alive = janitor_budget.alive_of(ctx)
            if alive is not None and not alive():
                out["skipped"].append(f"{KIND}: {path} - delete cut short: "
                                      "budget spent")
                continue
            blockers = busy_blockers(janitor_worktrees._holders(path, procs or []))
            if busy_hit(settings, path, cfg, out):
                out["skipped"].append(f"{KIND}: {path} - busy, blocked_by {blockers}")
            else:
                out["errors"].append(f"{KIND}: {path}: still busy, "
                                     f"blocked_by {blockers}")
            continue
        if not dry:
            sizes = ctx.get("sizes")
            if sizes is not None:
                sizes.forget(path)         # gone: its cached size is stale
        caps["count"] += 1
        action = "would delete" if dry else "deleted"
        out["reaped"].append(f"{KIND}: {path} -> {action} ({info['reason']})")
    for repo_root in sorted(prune_repos) if not dry else ():
        seams.git(Path(repo_root), "worktree", "prune")
