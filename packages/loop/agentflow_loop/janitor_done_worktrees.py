"""The `done_worktrees` janitor kind: reap dispatch worktrees whose queue row
is Done or Superseded.

Why a second worktree kind beside `dispatch_worktrees`: that kind proves "dead
and pushed" for sa-* helpers and prefix trees with quarantine semantics, and it
has no notion of a directive row - so on 2026-10-10 it reaped nothing while 431
worktrees (98.9 GB) filled C:. This kind starts from the queue row: a worktree
named `<repo>--<slug>` whose matching `docs/directives/*.md` row is Done or
Superseded is reaped when the tree is clean, HEAD is contained in a remote, it
is old enough, no live process roots in it, and the repo is not protected.

It is a REAL delete, not a quarantine move - freeing disk is the whole point;
the safety is the proof, not the trash. `git worktree remove --force` runs
first; when git leaves the folder behind (the measured "Directory not empty"
trap), `janitor_winrm.rmtree` follows through, and `git worktree prune` runs
once per repo after the batch. The count cap applies; the byte cap does not.

Classes per folder: ``reapable`` (linked worktree, row Done/Superseded, owned
by the queue, clean, pushed, old, unheld),
``keep`` (a real worktree failing one leg), ``reported`` (orphan folders,
junction shells - never deleted); ``_``-prefixed dirs and
``.agentflow-prewarm`` markers are infrastructure, skipped silently.

Ownership and orphans (2026-12-14): the janitor deleted six hand-made
``ExampleMCP--*`` folders whose git registrations had vanished. Their names
matched Done rows, and an orphan folder was reaped outright, with no dirty or
pushed proof - uncommitted work was lost. Now:

- an orphan folder (``.git`` file pointing at an admin dir that is gone) is
  ALWAYS report-only: with no registration, git cannot say whether it holds
  uncommitted or unpushed work, and the queue's ownership marker is gone too;
- a registered tree is reaped only when the queue provably made it: its admin
  dir holds the ``agentflow-owner.json`` marker naming this path
  (``directive_queue_mcp.worktree_owner.mark_owned``), or the tree is checked out on
  the row's own ``Branch``. A name that merely matches a row proves nothing;
- the delete target must be a real direct child of the worktrees root, and a
  refused ``git worktree remove`` keeps the folder (only git's own "directory
  not empty" leftover falls through to the tree delete).

Classification costs at most two git calls per folder (``status --porcelain
--branch``, ``merge-base``); the directory-size walk runs only for rows being
reaped or reported. Every candidate lands in ``out["candidates"]`` as
{class, path, bytes, row, reason} for the CLI's table, and the last measured
reapable total is cached in ``<state_dir>/janitor/done_worktrees.json`` for
`doctor` to read without walking the root itself.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from agentflow_loop.janitor_done_skips import (                    # noqa: F401  re-exports
    _SKIPS_NAME, _SkipStore, _fingerprint, _gitdir_of, _head_sha, _repo_gitdir,
    _repo_root_of, _resolve_ref, _skippable, _skips_path)
from agentflow_loop.janitor_worktree_proofs import is_link, same_volume

KIND = "done_worktrees"

REAP_STATUSES = ("Done", "Superseded")
DEFAULT_MIN_AGE_MINUTES = 60
#: A worktree already classified keep:dirty/unpushed whose fingerprint holds
#: is skipped this many hours (Janitor_Pass_Progress_And_Row_Hardstop item 3)
#: - the pass budget then goes to rows that can still change. 0 disables.
DEFAULT_KEEP_SKIP_HOURS = 6.0
WARN_BYTES = 10 * 2 ** 30          # ~10 GB of reapable worktrees: doctor warns
_STATE_NAME = "done_worktrees.json"

_HEX_SUFFIX = re.compile(r"-[0-9a-f]{6}$")


def _kind_cfg(settings) -> dict:
    """[janitor.done_worktrees] - plain permissive dict, like _kind_cfg."""
    raw = getattr(settings, "janitor", None) or {}
    get = raw.get if isinstance(raw, dict) else (lambda k, d=None: getattr(raw, k, d))
    sec = get(KIND, {})
    sec = sec if isinstance(sec, dict) else {}
    return {"min_age_minutes": float(sec.get("min_age_minutes", DEFAULT_MIN_AGE_MINUTES)),
            "keep_skip_hours": float(sec.get("keep_skip_hours",
                                            DEFAULT_KEEP_SKIP_HOURS) or 0)}


# --- seams (every world read goes through these) ------------------------------------


def _root(settings, seams) -> Path | None:
    """The worktrees root, from the seam only - this kind real-deletes, so it
    never falls back to an env-derived root the caller did not name
    (default_seams always provides it; a seams namespace without it means the
    caller scoped nothing, and nothing is the right scan)."""
    fn = getattr(seams, "worktrees_root", None)
    if not callable(fn):
        return None
    try:
        return Path(fn())
    except (TypeError, OSError):
        return None


def _procs(seams) -> list | None:
    try:
        rows = seams.list_processes()
    except Exception:                                                # noqa: BLE001
        return None
    return list(rows) if rows else None                              # empty = unreadable


# --- the row match: <repo>--<slug> -> docs/directives/*.md -------------------------


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _slug_core(slug: str) -> str:
    """Normalised slug minus a trailing 6-hex collision suffix (branch_name's
    33+6 truncation for long directive stems)."""
    return _HEX_SUFFIX.sub("", _norm(slug))


def _slug_forms(repo: str, stem: str) -> set[str]:
    """Every slug a worktree dir may carry for this directive file: the bare
    stem, `repo-stem` (branch_name's normal shape), and `repo-stem[:33]` for
    the truncated long-name form whose hex tail _slug_core already removed."""
    r, s = _norm(repo), _norm(stem)
    return {s, f"{r}-{s}", f"{r}-{s[:33].rstrip('-')}"}


def _repo_tail(name: str):
    """(repo, slug) for <repo>--<slug> dispatch names, None for anything else."""
    if "--" in name:
        repo, _, slug = name.partition("--")
        if repo and slug:
            return repo, slug
    return None


def _find_row(settings, tail) -> tuple[object, str, str]:
    """(DirectiveInfo|None, status, reason). reason is set only on failure.
    Status is read exactly as kill._status_of does: the parsed block's
    queue_label first, then explicit_status - '' when neither exists."""
    repo, slug = tail
    try:
        directives = Path(settings.workspace) / repo / "docs" / "directives"
        files = [f for f in directives.rglob("*.md")
                 if f.name.upper() != "TEMPLATE.MD"] if directives.is_dir() else []
    except OSError:
        files = []
    try:
        from directive_queue_mcp import scanner as _scanner
        _qname = _scanner.queue_name
    except Exception:                                            # noqa: BLE001
        _qname = lambda p: p.name                    # standalone: basename rows
    core = _slug_core(slug)
    # A subdirectory row's branch slug flattens 'rebuild/Foo.md' to 'rebuild-Foo'
    # (queue_branch_name); match on that stem, not the basename the top-level
    # twin also carries.
    matches = [f for f in files
               if core in _slug_forms(
                   repo, Path(_qname(f).replace("/", "-").replace("\\", "-")).stem)]
    if not matches:
        return None, "", "no matching directive row"
    if len(matches) > 1:
        return None, "", f"ambiguous directive row match ({len(matches)} files)"
    try:
        from agentflow_loop import kill
        from directive_queue_mcp import scanner
        info = scanner.parse_directive(repo, matches[0])
    except Exception:                                                # noqa: BLE001
        return None, "", "directive row unreadable"
    return info, kill._status_of(info), ""


# --- the worktree shape probes ------------------------------------------------------


def _is_infra(path: Path) -> bool:
    """`_`-prefixed dirs and prewarm pool slots: infrastructure, skipped silently."""
    if path.name.startswith("_"):
        return True
    try:
        return (path / ".agentflow-prewarm").exists()
    except OSError:
        return False


def _age_minutes(path: Path, now) -> float | None:
    try:
        return (now.timestamp() - path.stat().st_mtime) / 60
    except OSError:
        return None


def _head(status: str) -> tuple[bool, str | None, bool]:
    """(detached, upstream_ref|None, dirty) from `status --porcelain --branch`:
    the `##` header carries the branch line; any other line means dirty. An
    upstream of `a...b` is reported as `b`; [ahead n] is stripped."""
    detached, upstream, dirty = False, None, False
    for line in status.splitlines():
        if line.startswith("##"):
            body = line[2:].strip()
            if "no branch" in body:
                detached = True
            elif "..." in body:
                upstream = body.split("...", 1)[1].split("[", 1)[0].split(" ", 1)[0].strip()
            continue
        if line.strip():
            dirty = True
    return detached, upstream, dirty


def _local_branch(status: str) -> str | None:
    """The checked-out branch from the `##` header (`## a...b [ahead 1]` or
    `## a`), None when detached, unborn or absent."""
    for line in status.splitlines():
        if not line.startswith("##"):
            continue
        body = line[2:].strip()
        if not body or "no branch" in body or body.startswith(("HEAD", "No commits yet",
                                                               "Initial commit")):
            return None
        return body.split("...", 1)[0].split(" ", 1)[0].strip() or None
    return None


def _ownership(path: Path, admin: Path, status: str, row_branch) -> str | None:
    """None when the queue provably made this tree (owner marker naming this
    path, or checked out on the row's own branch); else the keep reason."""
    try:
        from directive_queue_mcp.worktree_owner import owned_by_queue
        if owned_by_queue(path, admin):
            return None
    except Exception:                                                # noqa: BLE001
        pass                                      # unreadable marker: branch proof only
    local = _local_branch(status)
    want = str(row_branch or "").strip()
    if want and local and local == want:
        return None
    return (f"ownership unclear: no queue owner marker and branch "
            f"{local or '(none)'} is not the row's {want or '(none)'}")


def _inside(path: Path, root: Path) -> bool:
    """`path` is a real direct child of `root` (both resolved): the delete never
    reaches through a link or outside the managed worktrees root."""
    try:
        return path.resolve().parent == root.resolve() and not is_link(path)
    except (OSError, RuntimeError):
        return False


# --- classify ------------------------------------------------------------------------


def _classify(settings, path: Path, cfg: dict, now, seams, procs) -> dict:
    """One candidate-table row: {class, path, bytes, row, reason, repo_root, orphan}.
    class is reapable | keep | reported; bytes is filled later for rows being
    reaped or reported (the walk is expensive)."""
    info = {"class": "keep", "path": str(path), "bytes": None, "row": "",
            "reason": "", "repo_root": None, "orphan": False}

    def out(cls: str, reason: str):
        info["class"], info["reason"] = cls, reason
        return info

    if is_link(path):
        return out("reported", "junction/symlink - never deleted")
    if not (path / ".git").is_file():   # is_file() is False on OSError too
        return out("reported", "no .git file - junction shell or plain dir")
    admin = _gitdir_of(path / ".git")
    if admin is None:
        return out("reported", ".git file unreadable")
    orphan = not admin.is_dir()
    info["orphan"] = orphan
    cls_fail = "reported" if orphan else "keep"   # orphan failures surface; a real
                                                # worktree's do not delete either way
    tail = _repo_tail(path.name)
    repo = tail[0] if tail else ""
    repo_root = _repo_root_of(admin)
    if repo_root is None and repo:
        repo_root = Path(settings.workspace) / repo
    info["repo_root"] = str(repo_root) if repo_root else None
    # Protection is proven against both the name part and the repo that OWNS
    # the tree (the F1 lesson) - a spoofed `<repo>--` name sails past neither.
    if repo and seams.is_protected(repo):
        return out(cls_fail, f"protected repo ({repo})")
    if repo_root is not None and seams.is_protected(repo_root.name):
        return out(cls_fail, f"protected repo ({repo_root.name})")
    if tail is None:
        return out(cls_fail, "not a <repo>--<slug> name")
    d, status, why = _find_row(settings, tail)
    if d is None:
        return out(cls_fail, why)
    info["row"] = status
    if status not in REAP_STATUSES:
        return out(cls_fail, f"row {status or '(no status)'}")
    age = _age_minutes(path, now)
    if age is None:
        return out(cls_fail, "unstat-able")
    if age < cfg["min_age_minutes"]:
        return out(cls_fail, f"young ({age:.0f}m < {cfg['min_age_minutes']:.0f}m)")
    if procs is None:
        return out(cls_fail, "process list unavailable")
    from agentflow_loop import janitor_worktrees
    if janitor_worktrees._holders(path, procs):
        return out(cls_fail, "in use")
    if orphan:
        # No registration: git cannot prove clean or pushed, and the queue's
        # owner marker went with the admin dir. Never delete (2026-12-14).
        return out("reported", f"orphan folder (git registration gone), row {status}: "
                               "cannot prove clean/pushed/owned - report only")
    code, st = seams.git(path, "status", "--porcelain", "--branch")
    if code != 0:
        return out("keep", "git unreadable")
    detached, upstream, dirty = _head(st)
    if dirty:
        return out("keep", "dirty")
    if detached:
        return out("keep", "detached HEAD - not pushed")
    unowned = _ownership(path, admin, st, getattr(d, "branch", None))
    if unowned is not None:
        return out("keep", unowned)
    ref = upstream or f"origin/{getattr(d, 'branch', None) or tail[1]}"
    code, _ = seams.git(path, "merge-base", "--is-ancestor", "HEAD", ref)
    if code != 0:
        return out("keep", f"unpushed (HEAD not contained in {ref})")
    return out("reapable", f"row {status}, clean, pushed, age {age:.0f}m")


# --- the pass ------------------------------------------------------------------------


def done_worktrees(settings, now, seams, out, ctx) -> None:
    """One pass over the worktrees root: classify every folder, real-delete the
    reapable ones, report the rest with reasons, then prune each touched repo
    once. Respects ctx["dry_run"] and the count cap (never the byte cap).
    Rows run under the pass's budget gate + resume cursor (janitor_budget);
    a folder whose last verdict was a skippable keep and whose fingerprint
    holds is answered from the skip store for keep_skip_hours instead of
    paying the two git calls again."""
    from agentflow_loop import janitor, janitor_budget, janitor_winrm

    cfg = _kind_cfg(settings)
    root = _root(settings, seams)
    if root is None or not root.is_dir():
        out["skipped"].append(f"{KIND}: worktrees root unreadable")
        return
    if not same_volume(root, Path(settings.state_dir)):
        out["errors"].append(
            f"{KIND}: worktrees root and state_dir are on different volumes; "
            "refusing to delete across the boundary - point them at the same volume")
        return
    try:
        entries = sorted(p for p in root.iterdir() if p.is_dir())
    except OSError as exc:
        out["errors"].append(f"{KIND}: {root}: {exc}")
        return
    procs = _procs(seams)
    dry, caps = ctx["dry_run"], ctx["caps"]
    candidates = out.setdefault("candidates", [])
    prune_repos: set[str] = set()
    reap_count, reap_bytes = 0, 0
    # The keep-fingerprint skip store: live on a real budgeted pass (the same
    # contract as the cursors - a preview classifies everything, for real).
    skips = (_SkipStore(settings, cfg["keep_skip_hours"])
             if ctx.get("cursors") is not None and not ctx.get("preview")
             and cfg["keep_skip_hours"] > 0
             else None)
    for path in janitor_budget.budgeted_rows(ctx, KIND, entries, out):
        if _is_infra(path):
            continue
        fp = _fingerprint(path) if skips is not None else None
        cached = skips.lookup(path, fp, now.timestamp()) \
            if fp is not None else None
        if cached is not None:
            candidates.append(cached)
            if ctx["log"]:
                entry = {"kind": KIND, "path": str(path),
                         "bytes": None, "row": cached["row"],
                         "class": "keep",
                         "reason": cached["reason"],
                         "fp_skip": True, "dry_run": dry}
                janitor._log_row(settings, entry, ctx, now=now)
            out["skipped"].append(
                f"{KIND}: {cached['path']} - {cached['reason']}")
            continue
        try:
            info = _classify(settings, path, cfg, now, seams, procs)
        except Exception as exc:                                     # noqa: BLE001
            out["errors"].append(f"{KIND}: {path}: classify failed: {exc}")
            continue
        if skips is not None:
            if fp is not None and info["class"] == "keep" \
                    and _skippable(info["reason"]):
                skips.remember(path, fp, info, now.timestamp())
            else:
                skips.drop(path)
        if info["class"] in ("reapable", "reported"):
            info["bytes"] = janitor_budget.dir_bytes(ctx, path, now)
        candidates.append(info)
        if ctx["log"]:
            entry = {"kind": KIND, "path": str(path),
                     "bytes": info["bytes"], "row": info["row"],
                     "class": info["class"], "reason": info["reason"],
                     "dry_run": dry}
            janitor._log_row(settings, entry, ctx, now=now)
        line = f"{KIND}: {info['path']} - {info['reason']}"
        if info["class"] == "keep":
            out["skipped"].append(line)
            continue
        if info["class"] == "reported":
            out["reported"].append(line)
            continue
        reap_count += 1
        reap_bytes += info["bytes"] or 0
        if caps["count"] >= ctx["cfg"]["max_per_pass"]:
            info["class"], info["reason"] = "keep", "max_per_pass reached"
            out["skipped"].append(f"{KIND}: {info['path']} - {info['reason']}")
            continue
        if not _inside(path, root) or info["orphan"] or not info["repo_root"]:
            # Belt over _classify: never outside the managed root, never an
            # orphan, never without the owning repo to deregister from.
            info["class"], info["reason"] = "reported", "refused: outside root, orphan or no repo"
            out["reported"].append(f"{KIND}: {info['path']} - {info['reason']}")
            continue
        if not dry:
            try:
                # Links first: `git worktree remove` will not delete a dir still
                # holding junctions (a pooled .venv included), and leaves a shell.
                if path.exists():
                    janitor._unlink_links(
                        path, alive=janitor_budget.alive_of(ctx))
                code, msg = seams.git(Path(info["repo_root"]), "worktree", "remove",
                                      "--force", str(path))
                prune_repos.add(info["repo_root"])
                if code != 0 and path.exists() and "not empty" not in str(msg).lower():
                    # Locked, or no longer a registered worktree (the registration
                    # vanished since classify): KEEP, never rmtree.
                    out["errors"].append(f"{KIND}: {path}: git worktree remove "
                                         f"refused ({code}): {str(msg)[:200]}")
                    continue
                if path.exists():
                    janitor_winrm.rmtree(path,
                                         alive=janitor_budget.alive_of(ctx))
            except Exception as exc:                                 # noqa: BLE001
                out["errors"].append(f"{KIND}: {path}: reap failed: {exc}")
                continue
        if not dry and path.exists():
            alive = janitor_budget.alive_of(ctx)
            if alive is not None and not alive():
                out["skipped"].append(f"{KIND}: {path} - delete cut short: "
                                      "budget spent")
            else:
                out["errors"].append(f"{KIND}: {path}: still present after reap")
            continue
        if not dry:
            sizes = ctx.get("sizes")
            if sizes is not None:
                sizes.forget(path)        # gone: its cached size is stale
        caps["count"] += 1
        action = "would delete" if dry else "deleted"
        out["reaped"].append(f"{KIND}: {path} -> {action} ({info['reason']})")
    if not dry:
        for repo_root in sorted(prune_repos):
            try:
                seams.git(Path(repo_root), "worktree", "prune")
            except Exception as exc:                                 # noqa: BLE001
                out["errors"].append(f"{KIND}: {repo_root}: prune failed: {exc}")
    if skips is not None:
        skips.flush()      # once per kind pass - a killed pass just re-classifies
    if ctx["log"]:
        # The measurement cache is a real pass's output, like the audit log -
        # a --dry-run preview still writes nothing, doctor reads the cache.
        _save_state(settings, reap_count, reap_bytes)


# --- the doctor line: reads the cached measurement, never walks the root ----------


def _state_path(settings) -> Path:
    return Path(settings.state_dir) / "janitor" / _STATE_NAME


def _save_state(settings, count: int, total_bytes: int) -> None:
    """Refresh the reapable-total cache the doctor line reads. The walk that
    produced these numbers took ~1 s/worktree by hand; doctor never pays it."""
    try:
        p = _state_path(settings)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(
            {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
             "reapable": count, "bytes": total_bytes}), encoding="utf-8")
    except OSError:
        pass


def doctor_line(settings) -> tuple[bool, str]:
    """(healthy, text): the last measured reapable set from the janitor state
    file; warns above 10 GB. No measurement yet is healthy information."""
    try:
        data = json.loads(_state_path(settings).read_text(encoding="utf-8"))
        count, total = int(data.get("reapable") or 0), int(data.get("bytes") or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        return True, ("done-worktrees: no measurement yet - "
                      "run `agentflow janitor --kind done_worktrees` to measure")
    text = (f"done-worktrees: {count} reapable, {total / 2 ** 30:.1f} GB "
            f"(measured {data.get('ts')})")
    if total > WARN_BYTES:
        return False, text
    return True, text
