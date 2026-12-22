"""The reconcile step: one idempotent pass keeping local main, the canonical
remote and the ff-only mirrors converged
(docs/superpowers/specs/2026-10-04-main-reconcile.md section 3).

reconcile_classify decides; this module gathers the Facts and executes the
Action list through injectable seams, called once per liveness pass from
update.run. It must be safe every few minutes: every push is non-forced, a
rebase covers only unpublished queue commits, the one merge conflict it
resolves lives inside docs/directives/ under queue_merge's rule, and
reconcile.lock plus a re-read of HEAD guard every mutating leg. The
[reconcile] table defaults to `enabled = false`, `dry_run = true` - a fresh
install logs the plan it would run and changes nothing (rollout step 2).
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import messages, pushing, reconcile_classify as rc
from agentflow_loop.config import REPO_ROOT
from agentflow_loop.messages import Message

LOCK_NAME = "reconcile.lock"
LOCK_TTL_S = 600                        # a held lock is honoured for ten minutes, then stale
DIRECTIVES_PREFIX = "docs/directives/"  # the only tree the merge leg may resolve inside
MUTATING = frozenset({"ff_local", "rebase_local", "merge_remote"})


# --- gather_facts --------------------------------------------------------------


def gather_facts(repo, remotes, seams) -> rc.Facts:
    """One `git fetch --all --prune`, then per-remote rev-list/cherry/log reads.

    `remotes` = {"canonical": <name|None>, "mirrors": (<name>, ...),
                 "state_dir": <Path|None>, "gh_user": {<name>: <user|None>}}.
    A remote whose fetch failed becomes unreachable facts - canonical=None for
    the canonical name, a skipped entry for a mirror - never an exception.
    """
    repo = Path(repo)
    git = seams.git
    log = _log_of(seams)
    canonical_name = remotes.get("canonical")
    mirror_names = tuple(remotes.get("mirrors", ()))
    wanted = ([canonical_name] if canonical_name else []) + list(mirror_names)

    code, _ = git(repo, "fetch", "--all", "--prune")
    unreachable = set()
    if code != 0:
        for name in wanted:                      # find which remote(s) failed
            c, _ = git(repo, "fetch", name, "--prune")
            if c != 0:
                unreachable.add(name)
    for name in unreachable:
        log(f"reconcile: remote {name} unreachable - skipped")

    published = _published_shas(git, repo)
    canonical = None
    if canonical_name and canonical_name not in unreachable:
        canonical = _remote_facts(git, repo, canonical_name, published)
        if canonical is None:
            log(f"reconcile: {canonical_name}/main unreadable - treated as unreachable")
    mirrors = []
    for name in mirror_names:
        if name in unreachable:
            continue
        facts = _remote_facts(git, repo, name, published)
        if facts is None:
            log(f"reconcile: {name}/main unreadable - skipped")
            continue
        mirrors.append(facts)

    return rc.Facts(
        branch=_branch(git, repo),
        tracked_dirty=_tracked_dirty(git, repo),
        in_progress=_in_progress(repo, seams),
        locked=_lock_held(remotes.get("state_dir")),
        canonical=canonical,
        mirrors=tuple(mirrors))


def _log_of(seams):
    log = getattr(seams, "log", None)
    return log if callable(log) else (lambda line: None)


def _sha(git, repo, ref) -> str:
    code, out = git(repo, "rev-parse", ref)
    return out.strip() if code == 0 else ""


def _branch(git, repo) -> str:
    code, out = git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    return out.strip() if code == 0 else ""


def _tracked_dirty(git, repo) -> bool:
    code, out = git(repo, "status", "--porcelain", "--untracked-files=no")
    return code == 0 and bool(out.strip())


def _in_progress(repo, seams) -> bool:
    """The existing update.IN_PROGRESS markers (MERGE_HEAD, rebase-merge/-apply)."""
    from agentflow_loop import update
    for marker in update.IN_PROGRESS:
        code, path = seams.git(repo, "rev-parse", "--git-path", marker)
        if code == 0 and seams.exists(update._repo_path(repo, path)):
            return True
    return False


def _lock_path(state_dir) -> Path | None:
    return Path(state_dir) / LOCK_NAME if state_dir else None


def _lock_held(state_dir) -> bool:
    path = _lock_path(state_dir)
    if path is None:
        return False
    try:
        age = time.time() - path.stat().st_mtime
    except OSError:
        return False
    return age < LOCK_TTL_S


def _published_shas(git, repo) -> frozenset:
    """Every sha some remote ref (or local main) contains - the
    local_only_published_elsewhere universe per remote."""
    code, out = git(repo, "rev-list", "main", "--remotes")
    return frozenset(out.split()) if code == 0 else frozenset()


def _remote_facts(git, repo, name, published) -> rc.RemoteFacts | None:
    code, out = git(repo, "rev-list", "--left-right", "--count", f"main...{name}/main")
    if code != 0:
        return None
    parts = out.split()
    if len(parts) < 2:
        return None
    try:
        ahead, behind = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    remote_only = _side_commits(git, repo, f"main..{name}/main", "main", f"{name}/main")
    local_only = _side_commits(git, repo, f"{name}/main..main", f"{name}/main", "main")
    if remote_only is None or local_only is None:
        return None
    return rc.RemoteFacts(
        name=name, ahead=ahead, behind=behind,
        remote_only=tuple(remote_only), local_only=tuple(local_only),
        local_only_published_elsewhere=frozenset(c.sha for c in local_only) & published)


def _side_commits(git, repo, rng, cherry_upstream, cherry_head) -> list[rc.SideCommit] | None:
    """The commits unique to `rng`'s head side: subject and touched paths from
    one --name-only log, merges from rev-list --merges, patch_in_other from
    `git cherry`'s '-' lines."""
    code, out = git(repo, "log", "--format=%H%x1f%s", "--name-only", rng)
    if code != 0:
        return None
    cherry = _cherry_map(git, repo, cherry_upstream, cherry_head)
    merges = _merge_shas(git, repo, rng)
    commits, sha, subject, paths = [], None, "", []

    def flush():
        if sha is not None:
            commits.append(rc.SideCommit(sha=sha, subject=subject, paths=tuple(paths),
                                         is_merge=sha in merges,
                                         patch_in_other=cherry.get(sha, False)))

    for line in out.splitlines():
        if "\x1f" in line:
            flush()
            sha, _, subject = line.partition("\x1f")
            sha, subject, paths = sha.strip(), subject.strip(), []
        elif line.strip() and sha is not None:
            paths.append(line.strip())
    flush()
    return commits


def _cherry_map(git, repo, upstream, head) -> dict:
    """`git cherry <upstream> <head>`: sha -> patch_in_other ('-' lines only)."""
    code, out = git(repo, "cherry", upstream, head)
    marks = {}
    if code != 0:
        return marks
    for line in out.splitlines():
        mark, _, sha = line.partition(" ")
        if sha.strip():
            marks[sha.strip()] = mark == "-"
    return marks


def _merge_shas(git, repo, rng) -> frozenset:
    code, out = git(repo, "rev-list", "--merges", rng)
    return frozenset(out.split()) if code == 0 else frozenset()


# --- execute -------------------------------------------------------------------


def execute(plan, repo, seams, dry_run, state=None, remotes=None, relation=None) -> dict:
    """Run one plan's actions through the seams.

    With dry_run the pass only logs `reconcile: would <kind> <remote> <detail>`
    per action and touches nothing - not even a rev-parse. A mutating leg
    takes reconcile.lock first (removed in finally) and every action re-reads
    HEAD: a head that moved between actions means another writer is live, so
    the pass stops and reports (spec section 5, concurrent writer here).
    """
    repo = Path(repo)
    state = state if state is not None else {}
    remotes = remotes or {}
    git = seams.git
    log = _log_of(seams)
    done, acted, lock_taken = [], False, False

    def head() -> str:
        return _sha(git, repo, "HEAD")

    expected = "" if dry_run else head()

    def acquire_lock() -> bool:
        """Exclusive-create reconcile.lock; a stale one (past LOCK_TTL_S, same
        rule gather_facts applies) is broken and retaken. False = another pass
        holds it - the mutating leg reports and skips rather than break in."""
        nonlocal lock_taken
        path = _lock_path(remotes.get("state_dir"))
        if lock_taken or path is None:
            return True
        for _attempt in range(2):
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                with open(path, "x", encoding="utf-8") as handle:
                    handle.write(f"{os.getpid()}\n")
                lock_taken = True
                return True
            except FileExistsError:
                if _lock_held(remotes.get("state_dir")):
                    return False
                try:
                    path.unlink()
                except OSError:
                    return False
            except OSError:
                return False
        return False

    try:
        for action in plan:
            remote = action.remote or "-"
            if dry_run:
                log(f"reconcile: would {action.kind} {remote} {action.detail}")
                done.append(_record(action, "would"))
                continue
            current = head()
            if expected and current and current != expected:
                _report(seams, repo, state, remotes, action.remote,
                        f"HEAD moved to {current[:12]} between actions - pass stopped")
                done.append(_record(action, "aborted"))
                break
            status = _run_action(action, repo, seams, state, remotes, acquire_lock)
            done.append(_record(action, status))
            if status == "done" and action.kind not in ("none", "report"):
                acted = True
            if action.kind in MUTATING:
                expected = head()
            if status == "failed":
                break
    finally:
        if lock_taken:
            try:
                _lock_path(remotes.get("state_dir")).unlink()
            except (OSError, TypeError):
                pass
    return {"relation": relation, "actions": done, "acted": acted, "dry_run": dry_run}


def _record(action, status) -> dict:
    return {"kind": action.kind, "remote": action.remote,
            "detail": action.detail, "status": status}


def _run_action(action, repo, seams, state, remotes, acquire_lock) -> str:
    git = seams.git
    log = _log_of(seams)
    remote = action.remote
    if action.kind == "none":
        log(f"reconcile: none {remote or '-'} {action.detail}")
        return "done"
    if action.kind == "report":
        _report(seams, repo, state, remotes, remote, action.detail)
        return "reported"
    if action.kind in MUTATING and not acquire_lock():
        _report(seams, repo, state, remotes, remote,
                "reconcile.lock held by another pass - mutating leg skipped")
        return "failed"
    if action.kind == "ff_local":
        code, out = git(repo, "merge", "--ff-only", f"{remote}/main")
        if code != 0:
            _report(seams, repo, state, remotes, remote,
                    f"merge --ff-only {remote}/main failed: {out or f'exit {code}'}")
            return "failed"
        log(f"reconcile: ff_local {remote} done")
        return "done"
    if action.kind == "rebase_local":
        code, out = git(repo, "rebase", f"{remote}/main")
        if code != 0:
            _abort(git, repo, "rebase")
            _report(seams, repo, state, remotes, remote,
                    f"rebase onto {remote}/main failed: {out or f'exit {code}'} - aborted")
            return "failed"
        log(f"reconcile: rebase_local {remote} done")
        return "done"
    if action.kind == "merge_remote":
        return _merge_remote(action, repo, seams, state, remotes)
    if action.kind == "push_canonical":
        # Never push a head that would non-ff the canonical side (spec section 3
        # row 4): the ancestry check, then plain `push <canonical> HEAD:main`.
        code, _ = git(repo, "merge-base", "--is-ancestor", f"{remote}/main", "HEAD")
        if code != 0:
            _report(seams, repo, state, remotes, remote,
                    f"{remote}/main is not an ancestor of HEAD - not pushing")
            return "failed"
        ok, detail = _push(seams, repo, remote, "HEAD:main", remotes)
        if not ok:
            _report(seams, repo, state, remotes, remote,
                    f"push {remote} HEAD:main failed: {detail}")
            return "failed"
        log(f"reconcile: push_canonical {remote} done")
        return "done"
    if action.kind == "push_mirror":
        # The only push a mirror ever gets: canonical's sha, read just now -
        # never local HEAD, never a rebase, never --force.
        canonical = remotes.get("canonical")
        sha = _sha(git, repo, f"{canonical}/main")
        if not sha:
            _report(seams, repo, state, remotes, remote,
                    f"{canonical}/main unreadable - mirror push skipped")
            return "failed"
        ok, detail = _push(seams, repo, remote, f"{sha}:refs/heads/main", remotes)
        if not ok:
            _report(seams, repo, state, remotes, remote,
                    f"push {remote} {sha[:12]}:refs/heads/main failed: {detail}")
            return "failed"
        log(f"reconcile: push_mirror {remote} -> {sha[:12]} done")
        return "done"
    _report(seams, repo, state, remotes, remote, f"unknown action kind {action.kind!r}")
    return "failed"


def _push(seams, repo, remote, refspec, remotes) -> tuple[bool, str]:
    """seams.push / pushing.push by remote NAME (git resolves it), so a mirror
    configured with a gh_user gets that account's credentials."""
    push = getattr(seams, "push", None) or pushing.push
    gh_user = (remotes.get("gh_user") or {}).get(remote)
    return push(repo, remote, refspec, gh_user)


def _merge_remote(action, repo, seams, state, remotes) -> str:
    """`merge --no-edit <remote>/main` under the queue-merge conflict rule:
    each unmerged path must sit inside docs/directives/, resolves through
    queue_merge.merge_directive with C's text (the canonical side: stage 3
    when canonical itself is being merged in, stage 2 once local main already
    carries it), then git add and `commit --no-edit`. Any refusal - an outside
    path, an unreadable stage, a None merge - aborts the merge and reports."""
    git = seams.git
    log = _log_of(seams)
    remote = action.remote
    code, out = git(repo, "merge", "--no-edit", f"{remote}/main")
    if code == 0:
        log(f"reconcile: merge_remote {remote} merged clean")
        return "done"
    unmerged = _unmerged(git, repo)
    if not unmerged:
        _abort(git, repo, "merge")
        _report(seams, repo, state, remotes, remote,
                f"merge {remote}/main failed: {out or f'exit {code}'}")
        return "failed"
    outside = [p for p in unmerged if not p.startswith(DIRECTIVES_PREFIX)]
    if outside:
        _abort(git, repo, "merge")
        _report(seams, repo, state, remotes, remote,
                f"merge {remote}/main conflicts outside {DIRECTIVES_PREFIX} "
                f"({', '.join(outside)}) - aborted")
        return "failed"
    c_stage, o_stage = ("3", "2") if remote == remotes.get("canonical") else ("2", "3")
    for path in unmerged:
        stages = {stage: git(repo, "show", f":{stage}:{path}")   # add/add lacks :1:
                  for stage in ("1", "2", "3")}
        code_c, c_text = stages[c_stage]
        code_o, o_text = stages[o_stage]
        if code_c != 0 or code_o != 0:
            _abort(git, repo, "merge")
            _report(seams, repo, state, remotes, remote,
                    f"merge {remote}/main: unmerged stages unreadable for {path} - aborted")
            return "failed"
        merged = _merge_directive(c_text, o_text)
        if merged is None:
            _abort(git, repo, "merge")
            _report(seams, repo, state, remotes, remote,
                    f"merge {remote}/main: {path} refused by the queue-merge rule - aborted")
            return "failed"
        try:
            (repo / path).write_bytes(merged.encode("utf-8"))
        except OSError as exc:
            _abort(git, repo, "merge")
            _report(seams, repo, state, remotes, remote,
                    f"merge {remote}/main: could not write {path}: {exc}")
            return "failed"
        code, add_out = git(repo, "add", "--", path)
        if code != 0:
            _abort(git, repo, "merge")
            _report(seams, repo, state, remotes, remote,
                    f"merge {remote}/main: git add {path} failed: {add_out or f'exit {code}'}")
            return "failed"
    code, out = git(repo, "commit", "--no-edit")
    if code != 0:
        _abort(git, repo, "merge")
        _report(seams, repo, state, remotes, remote,
                f"merge {remote}/main: commit failed: {out or f'exit {code}'}")
        return "failed"
    log(f"reconcile: merge_remote {remote} resolved {len(unmerged)} directive conflict(s)")
    return "done"


def _unmerged(git, repo) -> list[str]:
    """`git ls-files -u` paths, first-seen order, deduplicated across stages."""
    code, out = git(repo, "ls-files", "-u")
    if code != 0:
        return []
    seen, order = set(), []
    for line in out.splitlines():
        _, _, path = line.partition("\t")
        path = path.strip()
        if path and path not in seen:
            seen.add(path)
            order.append(path)
    return order


def _merge_directive(c_text: str, other_text: str):
    """The conflict rule (queue_merge) - imported lazily like every other
    queue-package use here so importing this module stays cheap."""
    from directive_queue_mcp import queue_merge
    return queue_merge.merge_directive(c_text, other_text)


def _abort(git, repo, kind) -> None:
    """merge --abort / rebase --abort, retried once (spec section 5: Windows
    file locks can take the first try)."""
    code, _ = git(repo, kind, "--abort")
    if code != 0:
        git(repo, kind, "--abort")


def _report(seams, repo, state, remotes, remote, detail) -> None:
    """One `reconcile:` log line plus a messages.deliver once per distinct
    (local, canonical, mirror) sha triple, tracked under state key "reconcile"."""
    _log_of(seams)(f"reconcile: {remote or '-'}: {detail}")
    triple = _sha_triple(seams.git, repo, remotes, remote)
    seen = state.setdefault("reconcile", {})
    if seen.get("reported") == triple:
        return
    notify = getattr(seams, "notify", None)
    if notify is not None:
        messages.deliver(notify, Message(
            sender=getattr(seams, "sender", "agentflow"),
            category="alert",
            what=f"main reconcile: {detail}",
            affects=f"local/canonical/mirror: {triple}",
            reply="resolve the divergence by hand - reconcile reports, it does not force"))
    seen["reported"] = triple


def _sha_triple(git, repo, remotes, remote) -> str:
    canonical = remotes.get("canonical")
    local = _sha(git, repo, "HEAD")[:12] or "-"
    canon = (_sha(git, repo, f"{canonical}/main")[:12] or "-") if canonical else "-"
    mirror = (_sha(git, repo, f"{remote}/main")[:12] or "-") if remote else "-"
    return f"{local}:{canon}:{mirror}"


# --- run -------------------------------------------------------------------------


def _table(settings) -> dict:
    cfg = getattr(settings, "reconcile", None)
    return dict(cfg) if isinstance(cfg, dict) else {}


def _canonical_by_account(repo) -> str | None:
    """Resolve canonical by account (directive_queue_mcp's canonical_remote_name):
    the remote whose URL names the canonical account - origin on the laptop,
    the rfd62794-named remote on the Tower. None when nothing matches."""
    try:
        from directive_queue_mcp import config as dqconfig
        return dqconfig.canonical_remote_name(Path(repo), Path(repo).name)
    except Exception:                                                  # noqa: BLE001
        return None


def canonical_remote(settings, repo) -> str | None:
    """This checkout's canonical remote NAME, resolved exactly as run() does:
    `[reconcile] canonical` when set, else by account (_canonical_by_account).
    None when neither names one. update.py's publish/fast-forward resolves its
    base through this same call, so the two can never disagree about which
    remote is the copy of record (2026-12-03: update hardcoded `origin`, the
    diverged fork on the Tower, and rebased the live checkout onto it)."""
    return str(_table(settings).get("canonical") or "").strip() \
        or _canonical_by_account(repo)


def _remote_names_urls(git, repo) -> tuple[list[str], dict[str, str]]:
    """`git remote -v` -> (names in order, name -> push URL)."""
    code, out = git(repo, "remote", "-v")
    names, urls = [], {}
    if code != 0:
        return names, urls
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        name, url = parts[0], parts[1]
        if name not in names:
            names.append(name)
        if name not in urls or (len(parts) >= 3 and parts[2] == "(push)"):
            urls[name] = url
    return names, urls


def _gh_users(settings, urls) -> dict:
    """remote name -> gh_user, matched by URL against [pulse] push_remotes so
    pushing.push can carry the right account's credentials."""
    pulse = getattr(settings, "pulse", None)
    by_url = {}
    for entry in getattr(pulse, "push_remotes", ()) or ():
        if isinstance(entry, dict):
            by_url[str(entry.get("url"))] = entry.get("gh_user")
        else:
            by_url[str(entry)] = None
    return {name: by_url.get(url) for name, url in urls.items()}


def run(settings, state, seams) -> dict:
    """One reconcile pass: gather -> classify/plan -> execute. update.run calls
    this only when [reconcile] enabled; dry_run stays the default until an
    install turns it off."""
    from agentflow_loop import tick
    repo = Path(REPO_ROOT)
    cfg = _table(settings)
    names, urls = _remote_names_urls(seams.git, repo)
    canonical = canonical_remote(settings, repo)
    mirrors = tuple(str(m) for m in cfg.get("mirrors") or ()) \
        or tuple(n for n in names if n != canonical)
    remotes = {"canonical": canonical, "mirrors": mirrors,
               "state_dir": getattr(settings, "state_dir", None),
               "gh_user": _gh_users(settings, urls)}
    facts = gather_facts(repo, remotes, seams)
    plan = rc.plan(facts)
    work = SimpleNamespace(**vars(seams))
    work.log = lambda line: tick._log(settings, line)
    work.sender = messages.sender_of(settings)
    dry = bool(cfg.get("dry_run", True))
    relation = rc.classify(facts.canonical).value if facts.canonical else "unreachable"
    work.log(f"reconcile: pass relation={relation} "
             f"plan=[{', '.join(a.kind for a in plan)}] dry_run={dry}")
    return execute(plan, repo, work, dry, state=state, remotes=remotes, relation=relation)


def maybe_run(settings, state, seams) -> dict | None:
    """update.run's call site: a pass only when [reconcile] enabled. A failure is
    logged, never raised - the publish/ff-only steps after it still run."""
    if not _table(settings).get("enabled"):
        return None
    try:
        return run(settings, state, seams)
    except Exception as exc:                                        # noqa: BLE001
        from agentflow_loop import tick
        tick._log(settings, f"reconcile: pass failed: {exc}")
        return None
