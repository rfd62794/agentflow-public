"""The `dispatch_worktrees` janitor kind (D2): reaps proven-dead dispatch and
helper worktrees - and the stray processes still holding them.

Subagent runs leave four kinds of mess (the directive's (a)-(d)): a pushed,
merged worktree and its local branch left behind; `agentflow`/`python`/`bash`
children holding the directory open so Windows refuses the removal; and a
failed setup's empty worktree. This pass removes them - only with proof, and
always through the existing machinery: `_reap` + `_quarantine` (quarantine,
never delete), `_deregister`, `_log`, `_unlink_links`, the same seams.

A worktree is a candidate only under the worktrees root when its name starts
with a configured prefix (`sa-*` by default) or matches the dispatch shape
`<repo>--<branch-tail>`. A name is reaped only when ALL of these hold, each a
reason string when it fails: old enough (dir mtime or HEAD reflog), no live
process names it (an unreadable process table is a keep, never proof), the
tree is clean, its branch is pushed or carries no commits beyond base, and no
live run record or lease owns it. Processes holding an otherwise-reapable
worktree are stopped by tree-kill first; a busy removal records its blockers
and retries next pass rather than raising.
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

from agentflow_loop.janitor_worktree_proofs import (
    ancestor_pids, busy_blockers, busy_hit, is_link, needle_hit,
    porcelain_junk, same_volume,
)
from agentflow_loop.run_alive import run_alive
from agentflow_loop.janitor_worktrees_summary import (  # noqa: F401  re-exported
    KIND, doctor_line, last_pass_summary, report_text,
)


DEFAULT_PREFIXES = ("sa-",)
DEFAULT_BRANCH_PREFIXES = ("sa/",)
DEFAULT_MIN_AGE_HOURS = 2.0
DEFAULT_MAX_BUSY_RETRIES = 6
#: Process names the holder rule may stop - helpers and their wrappers only.
_HOLDING_NAMES = ("agentflow", "python", "bash", "sh", "git")
#: Branch names never deleted.
_NEVER_BRANCHES = ("main", "master")
_BUSY_JSON = "busy.json"


def _kind_cfg(settings) -> dict:
    """[janitor.dispatch_worktrees] - plain permissive dict, like _cfg."""
    raw = getattr(settings, "janitor", None) or {}
    get = raw.get if isinstance(raw, dict) else (lambda k, d=None: getattr(raw, k, d))
    sec = get(KIND, {})
    sec = sec if isinstance(sec, dict) else {}
    def _list(v, default):
        return list(v) if isinstance(v, (list, tuple)) else list(default)
    return {
        "prefixes": _list(sec.get("prefixes"), DEFAULT_PREFIXES),
        "branch_prefixes": _list(sec.get("branch_prefixes"), DEFAULT_BRANCH_PREFIXES),
        "min_age_hours": float(sec.get("min_age_hours", DEFAULT_MIN_AGE_HOURS)),
        "max_busy_retries": int(sec.get("max_busy_retries", DEFAULT_MAX_BUSY_RETRIES)),
    }


# --- seams (every world read goes through these; missing names get live defaults) ---


def _seam(seams, name, default):
    fn = getattr(seams, name, None)
    return fn if callable(fn) else default


def _root(settings, seams) -> Path | None:
    fn = _seam(seams, "worktrees_root", None)
    if fn is not None:
        try:
            return Path(fn())
        except (TypeError, OSError):
            return None
    try:
        from agentflow_loop import kill
        return kill._worktrees_root(settings)
    except Exception:                                                # noqa: BLE001
        return None


def _run_records(settings, seams) -> list | None:
    fn = _seam(seams, "run_records", None)
    if fn is not None:
        try:
            return list(fn() or [])
        except Exception:                                            # noqa: BLE001
            return None
    logs = getattr(settings, "dispatch_logs", None)
    if not logs:
        return None
    try:
        from agentflow_loop import kill
        return kill._read_records(Path(logs) / "runs.jsonl")
    except Exception:                                                # noqa: BLE001
        return None


def _live_leases(settings, seams) -> dict | None:
    fn = _seam(seams, "leases", None)
    if fn is not None:
        try:
            return dict(fn() or {})
        except Exception:                                            # noqa: BLE001
            return None
    try:
        from agentflow_loop import leases
        return leases.load(Path(settings.state_dir))
    except Exception:                                                # noqa: BLE001
        return None


def _stop_tree(seams, pid: int) -> None:
    fn = _seam(seams, "stop_tree", None)
    if fn is not None:
        fn(pid)
        return
    try:
        from devin_cli_mcp import process
        process.kill_tree(pid)
    except Exception:                                                # noqa: BLE001
        pass


def _procs(seams) -> list | None:
    try:
        rows = seams.list_processes()
    except Exception:                                                # noqa: BLE001
        return None
    return list(rows) if rows else None                              # empty = unreadable


# --- candidates and proofs --------------------------------------------------------


def _repo_tail(name: str):
    """(repo, slug) for <repo>--<slug> dispatch names, None for anything else -
    including sa-* helper names, which have no directive file to match a run
    record against (their ownership proof is the lease check, the root-repo
    protection check and the young-holder check; see _proof)."""
    if "--" in name:
        repo, _, slug = name.partition("--")
        if repo and slug:
            return repo, slug
    return None


def _is_candidate(path: Path, cfg: dict, seams) -> bool:
    name = path.name
    if name.startswith("_") or (path / ".agentflow-prewarm").exists():
        return False                        # pool slots and internals are infrastructure
    try:
        # A linked worktree carries .git as a FILE; a plain dir or a junction is
        # not ours to move (F6 - a link entry would move the pointer, not a tree).
        if not (path / ".git").is_file() or is_link(path):
            return False
    except OSError:
        return False
    if any(name.startswith(p) for p in cfg["prefixes"]):
        return True
    tail = _repo_tail(name)
    if tail is None:
        return False
    return not seams.is_protected(tail[0])


def _age_hours(path: Path, now: datetime, git) -> float | None:
    """The worktree's age: newest of dir mtime and its HEAD reflog time - a
    worktree still being committed into is young even if the dir is old."""
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    age = (now.timestamp() - mtime) / 3600
    try:
        code, out = git(path, "log", "-g", "-1", "--format=%ct")
        stamp = float(out.strip()) if code == 0 else 0.0
    except (TypeError, ValueError):
        stamp = 0.0
    if stamp:
        age = min(age, (now.timestamp() - stamp) / 3600)
    return age


def _norm(path: Path) -> str:
    try:
        return str(path.resolve()).lower()
    except OSError:
        return str(path).lower()


def _is_helper_name(name: str) -> bool:
    """A stoppable holder: agentflow/python/bash/sh/git - matched on the
    executable's stem so powershell.exe is never mistaken for sh."""
    stem = name.lower().rsplit(".", 1)[0]
    return stem in _HOLDING_NAMES


def _holders(path: Path, procs: list) -> list[dict]:
    """Process rows whose command line names the worktree - `cwd` is not in
    the process table, so the command line is the carrying signal. Boundary
    matching only: `Repo--x` never matches a cmdline naming `Repo--x-2`. Two
    spellings are tried: the resolved path AND the literal one - a cmdline
    carrying the junction/8.3 spelling still hits."""
    needles = {_norm(path), str(path).lower().replace("/", "\\")}
    out = []
    for row in procs:
        cmdline = str(row.get("cmdline") or "")
        if cmdline and any(needle_hit(n, cmdline) for n in needles):
            out.append(row)
    return out


def _branch_info(path: Path, git) -> dict | None:
    """{branch, sha, unpushed: bool|None, beyond: int|None} - None fields mean
    unreadable, which the caller treats as keep-not-proof."""
    code, branch = git(path, "rev-parse", "--abbrev-ref", "HEAD")
    if code != 0:
        return None
    branch = branch.strip()
    code, sha = git(path, "rev-parse", "HEAD")
    if code != 0:
        return {"branch": branch, "sha": None, "unpushed": None, "beyond": None}
    sha = sha.strip()
    code, ups = git(path, "rev-parse", "--abbrev-ref",
                    "--symbolic-full-name", "@{upstream}")
    base = ups.strip() if code == 0 and ups.strip() else "origin/main"
    code, out = git(path, "rev-list", "--count", f"{base}..HEAD")
    beyond = None
    if code == 0:
        try:
            beyond = int(out.strip())
        except ValueError:
            beyond = None
    code, remotes = git(path, "branch", "-r", "--contains", sha)
    on_remote = code == 0 and bool(remotes.strip())
    return {"branch": branch, "sha": sha, "upstream": base,
            "unpushed": not on_remote, "beyond": beyond}


def _owns_run(path: Path, tail, records, pid_alive) -> bool:
    """A non-terminal run pointing at this worktree: same repo, pid alive, and
    the record's file derives this slug through the queue's own naming."""
    if tail is None or records is None:
        return False
    repo, slug = tail
    try:
        from directive_queue_mcp import worktree as _wt
    except Exception:                                                # noqa: BLE001
        _wt = None
    for run in records:
        if str(run.get("repo") or "") != repo:
            continue
        if not run_alive(run, pid_check=pid_alive):
            continue
        filename = str(run.get("file") or "")
        if not filename:
            continue
        # The record's file is the queue name: a subdirectory row carries
        # 'rebuild/Foo.md', whose branch slug flattens the '/' to '-'.
        flat = filename.replace("/", "-").replace("\\", "-")
        if _wt is not None:
            try:
                if _wt.branch_name(repo, flat).split("/", 1)[-1] == slug:
                    return True
                continue
            except Exception:                                        # noqa: BLE001
                pass
        # The same naming, inlined: <repo>-<stem-hyphenated>-directive. Loose
        # matches keep the worktree - ambiguity fails closed.
        stem = flat.rsplit(".", 1)[0].replace("_", "-").lower()
        if slug.lower() in (stem, f"{repo.lower()}-{stem}-directive"):
            return True
    return False


def _owns_lease(path: Path, tail, claims) -> bool:
    """A live claims.json lease naming this worktree or its branch."""
    if claims is None:
        return False
    haystack = [path.name]
    if tail is not None:
        haystack += [tail[1], "/".join(tail)]
    for entry in claims.values():
        if not isinstance(entry, dict):
            continue
        text = " ".join(str(v) for v in entry.values()).lower()
        if any(h.lower() in text for h in haystack):
            return True
    return False


def _holder_keep(holders: list, cfg: dict, now) -> str | None:
    """keep reason when any holder is not ours to stop (non-helper) or not
    provably stale: a holder younger than the min age may be a live dispatch
    the run records have not caught yet - never kill it, and never reap under
    it (F3). Used at proof time AND on the fresh pre-kill re-read."""
    for r in holders:
        if not _is_helper_name(str(r.get("name") or "")):
            return "in use"
        try:
            created = float(r.get("created") or 0)
        except (TypeError, ValueError):
            created = 0.0
        if created <= 0 or (now.timestamp() - created) / 3600 < cfg["min_age_hours"]:
            return f"in use (holder pid {r.get('pid')} not provably stale)"
    return None


def _proof(path: Path, tail, cfg, now, seams, procs, records, claims) -> tuple[str | None, str | None]:
    """(keep_reason, proof) - one or the other. Every keep reason is a string;
    a reapable worktree gets a compact proof summary for the log."""
    git = seams.git
    age = _age_hours(path, now, git)
    if age is None:
        return "unstat-able", None
    if age < cfg["min_age_hours"]:
        return f"young ({age:.1f}h < {cfg['min_age_hours']}h)", None
    if procs is None:
        return "process list unavailable", None
    # F1: protection is proven against the repo that OWNS the worktree, not the
    # name part - a `sa-foo` of a protected repo, or a spoofed `--` name, can
    # never sail past the name check. Unresolvable ownership is a keep.
    root_repo = _repo_root(path, git)
    if root_repo is None:
        return "owning repo unresolved", None
    if seams.is_protected(root_repo.name):
        return f"protected repo ({root_repo.name})", None
    code, status = git(path, "status", "--porcelain", "--ignored")
    if code != 0:
        return "git unreadable", None
    junk = porcelain_junk(status)
    if junk is not None:
        return junk, None
    keep = _holder_keep(_holders(path, procs), cfg, now)
    if keep is not None:
        return keep, None
    info = _branch_info(path, git)
    if info is None:
        return "branch unreadable", None
    if info["unpushed"] and (info["beyond"] is None or info["beyond"] > 0):
        return f"unpushed work ({info['beyond']} commit(s) beyond {info['upstream']})", None
    if _owns_run(path, tail, records, seams.pid_alive):
        return "run active", None
    if _owns_lease(path, tail, claims):
        return "lease held", None
    proof = f"age {age:.1f}h, clean, pushed-or-empty, no run/lease"
    return None, proof


# --- stopping holders, the busy retry, the reap ------------------------------------


def _stop_holders(path: Path, procs: list, cfg, now, seams, out, ctx) -> None:
    """Piece 2: tree-kill the helper processes still naming a reapable
    worktree - dry_run reports them, never kills. Self and EVERY ancestor
    (the ppid chain) are never candidates - a janitor nested in a worktree's
    own shell must not kill its own tree."""
    dry = ctx["dry_run"]
    mine = ancestor_pids(procs, os.getpid())
    for row in _holders(path, procs):
        try:
            pid = int(row.get("pid") or 0)
        except (TypeError, ValueError):
            continue
        if pid in mine or pid <= 0:
            continue
        name = str(row.get("name") or "")
        if not _is_helper_name(name):
            continue
        age_h = (now.timestamp() - float(row.get("created") or now.timestamp())) / 3600
        if dry:
            out["reported"].append(
                f"{KIND}: would stop pid {pid} ({name}) holding {path.name}")
            continue
        _stop_tree(seams, pid)
        out["reported"].append(
            f"{KIND}: stopped pid {pid} ({name}, age {age_h:.1f}h) holding {path.name}")


def _repo_root(path: Path, git) -> Path | None:
    """The checkout owning this worktree, resolved while it still exists - the
    common-dir's parent, same for a linked worktree or a normal clone."""
    code, common = git(path, "rev-parse", "--git-common-dir")
    if code != 0 or not common.strip():
        return None
    c = Path(common.strip())
    return (path / c).resolve().parent if not c.is_absolute() else c.resolve().parent


def _delete_branch(repo_root: Path, info: dict, seams, out) -> None:
    """The local branch, after its worktree is gone: -d only, only when fully
    contained in a remote or tip==base, never main/master. -d itself refuses
    a branch checked out in another worktree - that guard stays."""
    branch = (info or {}).get("branch") or ""
    if not branch or branch in _NEVER_BRANCHES or branch == "HEAD":
        return
    code, remotes = seams.git(repo_root, "branch", "-r", "--contains",
                              info.get("sha") or "HEAD")
    contained = code == 0 and bool(remotes.strip())
    tip_is_base = info.get("beyond") == 0
    if not (contained or tip_is_base):
        return
    code, _ = seams.git(repo_root, "branch", "-d", branch)
    if code == 0:
        out["reported"].append(f"{KIND}: deleted branch {branch}")


def dispatch_worktrees(settings, now, seams, out, ctx) -> None:
    """One pass over the worktrees root: prove, stop holders, quarantine,
    deregister, drop the local branch - all through the shared machinery."""
    from agentflow_loop import janitor, janitor_budget

    cfg = _kind_cfg(settings)
    root = _root(settings, seams)
    if root is None or not root.is_dir():
        out["skipped"].append(f"{KIND}: worktrees root unreadable")
        return
    if not same_volume(root, Path(settings.state_dir)):
        out["errors"].append(
            f"{KIND}: worktrees root and state_dir are on different volumes; "
            "quarantine is os.rename-only - point state_dir at the same volume")
        return
    procs = _procs(seams)
    records = _run_records(settings, seams)
    claims = _live_leases(settings, seams)
    try:
        entries = sorted(p for p in root.iterdir() if p.is_dir())
    except OSError as exc:
        out["errors"].append(f"{KIND}: {root}: {exc}")
        return
    for path in janitor_budget.budgeted_rows(ctx, KIND, entries, out):
        tail = _repo_tail(path.name)
        if not _is_candidate(path, cfg, seams):
            continue
        try:
            keep, proof = _proof(path, tail, cfg, now, seams,
                                 procs, records, claims)
        except Exception as exc:                                     # noqa: BLE001
            out["errors"].append(f"{KIND}: {path}: proof failed: {exc}")
            continue
        if keep is not None:
            out["skipped"].append(f"{KIND}: {path} - {keep}")
            continue
        # F3: the caps bind BEFORE kills - a worktree the caps would refuse
        # never gets its holders stopped for nothing.
        caps, cap_cfg = ctx["caps"], ctx["cfg"]
        if caps["count"] >= cap_cfg["max_per_pass"]:
            out["skipped"].append(f"{KIND}: {path} - max_per_pass reached")
            continue
        if caps["bytes"] + janitor_budget.dir_bytes(ctx, path, now) > cap_cfg["max_bytes_per_pass"]:
            out["skipped"].append(f"{KIND}: {path} - max_bytes_per_pass reached")
            continue
        # TOCTOU: the pass-start snapshots can be minutes stale; a re-dispatch
        # into this worktree mid-pass must be seen before any kill or move.
        fresh_procs = _procs(seams)
        if fresh_procs is None:
            out["skipped"].append(f"{KIND}: {path} - process list unavailable")
            continue
        code, status = seams.git(path, "status", "--porcelain", "--ignored")
        if code != 0:
            out["skipped"].append(f"{KIND}: {path} - git unreadable")
            continue
        junk = porcelain_junk(status)
        if junk is not None:
            out["skipped"].append(f"{KIND}: {path} - {junk}")
            continue
        keep = _holder_keep(_holders(path, fresh_procs), cfg, now)
        if keep is not None:
            out["skipped"].append(f"{KIND}: {path} - {keep}")
            continue
        _stop_holders(path, fresh_procs, cfg, now, seams, out, ctx)
        try:
            info = _branch_info(path, seams.git)
            root_repo = _repo_root(path, seams.git)      # before the move - git needs it
        except Exception as exc:                                     # noqa: BLE001
            out["errors"].append(f"{KIND}: {path}: pre-move probe failed: {exc}")
            continue
        before_errors = len(out["errors"])
        janitor._reap(settings, path, KIND, proof, now, out, ctx,
                      after=lambda p=path, r=root_repo, i=info, s=seams: (
                          _deregister(r or p, p, s),
                          _delete_branch(r, i, s, out) if r else None))
        if len(out["errors"]) > before_errors and not ctx["dry_run"] and path.exists():
            blockers = busy_blockers(_holders(path, fresh_procs or []))
            if busy_hit(settings, path, cfg, out):
                out["errors"].pop()                       # busy is a skip, not an error
                out["skipped"].append(
                    f"{KIND}: {path} - busy, blocked_by {blockers}")
                entry = {"kind": KIND, "path": str(path),
                         "blocked_by": blockers, "skipped": True}
                fields = {"class": "keep", "reason": "busy",
                          "proof": ",".join(str(b) for b in blockers),
                          "bytes": None}
                janitor._log_row(settings, entry, ctx, now=now, fields=fields)
            else:
                out["errors"].append(
                    f"{KIND}: {path}: still busy after "
                    f"{cfg['max_busy_retries']} retries, blocked_by {blockers}")


def _deregister(repo_root: Path, path: Path, seams) -> None:
    """Drop the worktree registration once its dir is quarantined. Prune only:
    the dir is already gone, and `worktree remove --force` on the stale entry
    would force-delete a NEW live worktree if a re-dispatch recreated the same
    name in the gap (N1). --expire now clears the just-orphaned registration."""
    seams.git(repo_root, "worktree", "prune", "--expire", "now")
