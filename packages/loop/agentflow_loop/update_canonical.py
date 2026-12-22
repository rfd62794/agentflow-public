"""The canonical-remote machinery of update.run (split out of update.py at the
600-line ratchet): which remote is canonical, the proof that its main only moves
forward, the fast-forward containment check, the bounded rebase and its lock
cleanup, and the canonical push. See update.py's module docstring for why.

Every git call goes through `seams` exactly as update.py's do; tests drive it
with fakes.
"""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

from agentflow_loop import messages, pushing, reconcile, rfd_publish, tick
from agentflow_loop.messages import Message

BOOKKEEPING_PREFIX = "docs/directives/"  # plus STATUS.md and docs/coverage/:
COVERAGE_PREFIX = "docs/coverage/"       # what a queue-side commit may touch
                                         # (the daily coverage snapshot refresh)


def _repo_path(repo: Path, printed: str) -> Path:
    path = Path(printed)
    return path if path.is_absolute() else repo / path


def _notify_once(state: dict, seams, key: str, sha: str, message: Message) -> None:
    seen = state.setdefault("update", {})
    if seen.get(key) != sha:
        messages.deliver(seams.notify, message)
        seen[key] = sha


def canonical_remote(settings, repo: Path, seams=None) -> str | None:
    """The canonical remote's local NAME for this checkout, or None.

    Resolved through reconcile.canonical_remote - the same `[reconcile]
    canonical` / by-account helper (directive_queue_mcp.config.
    canonical_remote_name) reconcile and merge use - never a literal "origin":
    on the Tower `origin` is the fork and the canonical copy is
    `upstream` (rfd62794). A `canonical_remote(repo)` seam wins (tests)."""
    seam = getattr(seams, "canonical_remote", None) if seams is not None else None
    try:
        name = seam(repo) if seam is not None else reconcile.canonical_remote(settings, repo)
    except Exception:                                                  # noqa: BLE001
        return None
    name = str(name or "").strip()
    return name or None


def _refuse_no_canonical(settings, state: dict, seams) -> dict:
    _notify_once(state, seams, "no_canonical", "none", Message(
        sender=messages.sender_of(settings), category="alert",
        what="auto-update paused: no canonical remote",
        affects="neither [reconcile] canonical nor any remote URL naming the canonical "
                "account resolves on this checkout - refusing to rebase or fast-forward "
                "onto a guessed remote",
        reply="add the canonical remote (or set [reconcile] canonical); update retries "
              "each pass"))
    return {"skipped": "no canonical remote resolved - refusing to rebase or fast-forward"}


RESET_FLAG = "update-reset-canonical"


def _consume_reset_flag(settings) -> bool:
    """True once when <state_dir>/update-reset-canonical exists (and removes it):
    the one-file operator action that re-seeds update.canonical_head without
    editing levels.json under a running pulse."""
    state_dir = getattr(settings, "state_dir", None)
    if not state_dir:
        return False
    flag = Path(state_dir) / RESET_FLAG
    try:
        if not flag.exists():
            return False
        flag.unlink()
        return True
    except OSError:
        return False


def _canonical_head(repo: Path, settings, state: dict, seams, canon: str,
                    sha: str | None = None) -> tuple[str | None, dict | None]:
    """`<canon>/main`'s sha (or `sha`, a head this pass itself pushed to
    canonical), proven to DESCEND from the last-known canonical head
    (state["update"]["canonical_head"]) -> (sha, None); or (None, stop) when
    the ref is unreadable or has diverged/rewound. The diverged case is
    notified once per sha: a rewritten or misresolved canonical must never
    become a rebase base or a fast-forward target. The record only ever moves
    forward along canonical history."""
    ref = f"{canon}/main"
    if not sha:
        code, out = seams.git(repo, "rev-parse", ref)
        sha = out.strip().split()[0] if code == 0 and out.strip() else ""
    if not sha:
        return None, {"skipped": f"canonical ref {ref} unreadable - refusing to rebase "
                                 "or fast-forward"}
    seen = state.setdefault("update", {})
    last = str(seen.get("canonical_head") or "")
    if _consume_reset_flag(settings):
        # An operator confirmed the canonical remote after a refusal (doctor's
        # "update: canonical main diverged" row): re-seed from what it is now.
        last = ""
        seen.pop("canonical_head", None)
        tick._log(settings, f"update: canonical head re-seeded at {sha[:10]} "
                            "(update-reset-canonical flag)")
    if last and last != sha:
        code, _ = seams.git(repo, "merge-base", "--is-ancestor", last, sha)
        if code != 0:
            _notify_once(state, seams, "diverged_at", sha, Message(
                sender=messages.sender_of(settings), category="alert",
                what="auto-update paused: canonical main diverged",
                affects=f"{ref} ({sha[:10]}) does not descend from the last-known canonical "
                        f"head {last[:10]} - a rewritten or wrong remote is never a rebase "
                        "base",
                reply="confirm the canonical remote by hand; once it is right, drop "
                      "update.canonical_head from levels.json to re-seed it"))
            return None, {"skipped": f"{ref} is not a descendant of the last-known "
                                     f"canonical head {last[:10]}"}
    seen["canonical_head"] = sha
    seen.pop("diverged_at", None)
    return sha, None


def _contained_in_canonical(repo: Path, seams, target: str, canon_sha: str) -> bool:
    """Every commit `target` carries is already on canonical main - so a
    fast-forward to it can never pull in mirror-only work (a tag the diverged
    mirror carries, or the mirror's main itself)."""
    code, out = seams.git(repo, "rev-parse", target)
    sha = out.strip().split()[0] if code == 0 and out.strip() else ""
    if not sha:
        return False
    if sha == canon_sha:
        return True
    code, _ = seams.git(repo, "merge-base", "--is-ancestor", sha, canon_sha)
    return code == 0


#: Ceiling on the queue-commit rebase. Replaying a handful of directive-file
#: commits takes a second or two; 11:40 on 2026-12-03 it hung 20 minutes on a
#: detached HEAD holding packed-refs/HEAD and the queue lock.
REBASE_TIMEOUT_S = 90.0
ABORT_TIMEOUT_S = 30.0
#: How long update waits for the queue lock before leaving the commits for the
#: next pass (push_status holds it across a fetch + push).
QUEUE_LOCK_WAIT_S = 20.0
#: Lock files a KILLED rebase can leave behind (git-dir or common-dir).
REBASE_LOCKS = ("index.lock", "HEAD.lock", "ORIG_HEAD.lock", "AUTO_MERGE.lock",
                "REBASE_HEAD.lock", "packed-refs.lock", "refs/heads/main.lock")
TIMED_OUT = -9
#: _bounded_rebase's result when a rebase this call did not start is in progress.
FOREIGN_REBASE = -2
#: ... when the rebase failed AND the checkout was not restored (abort failed).
ABORT_FAILED = -3
_REBASE_DIRS = ("rebase-merge", "rebase-apply")


def git_bounded(repo: Path, *args, timeout: float) -> tuple[int, str]:
    """One local git call bounded by `timeout`, never waiting for an editor:
    the queue store's git (tree-kill on timeout, so a hung grandchild cannot
    keep the pipes - and index.lock - open; subprocess.run's own timeout kill
    leaves its communicate() waiting on them forever). (TIMED_OUT, reason) on
    a timeout, (-1, "") when git cannot run."""
    from directive_queue_mcp import store
    try:
        r = store.git(Path(repo), *map(str, args), timeout=timeout)
    except subprocess.TimeoutExpired:
        return TIMED_OUT, f"timed out after {timeout:g}s - process tree killed"
    except OSError:
        return -1, ""
    return r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()


def _git_dirs(repo: Path, seams) -> list[Path]:
    dirs = []
    for which in ("--git-dir", "--git-common-dir"):
        code, out = seams.git(repo, "rev-parse", which)
        if code == 0 and out.strip():
            path = _repo_path(repo, out.strip())
            if path not in dirs:
                dirs.append(path)
    return dirs


def _lock_paths(repo: Path, seams) -> list[Path]:
    return [d / name for d in _git_dirs(repo, seams) for name in REBASE_LOCKS]


def _rebase_dir(gitdir: Path) -> Path | None:
    """The in-progress rebase's state dir under `gitdir`, or None."""
    for name in _REBASE_DIRS:
        if (gitdir / name).is_dir():
            return gitdir / name
    return None


def _rebase_is_ours(state: Path, head_before: str, branch_ref: str = "refs/heads/main") -> bool:
    """The in-progress rebase is the one THIS call started: its recorded
    orig-head is the HEAD we recorded before starting, on our branch."""
    def read(name: str) -> str:
        try:
            return (state / name).read_text(encoding="utf-8").strip()
        except OSError:
            return ""
    return bool(head_before) and read("orig-head") == head_before \
        and read("head-name") == branch_ref


def _git_alive_in(repo: Path, seams) -> bool:
    """Another git process may be running against this repo (or we cannot tell):
    True. Scans for git.exe command lines naming the repo path; any scan
    failure reads as alive - deleting a lock needs positive proof of quiet."""
    seam = getattr(seams, "git_alive", None)
    if seam is not None:
        return bool(seam(repo))
    needle = str(Path(repo)).replace("\\", "/").lower()
    try:
        import psutil
        for proc in psutil.process_iter(["name", "cmdline"]):
            name = str(proc.info.get("name") or "").lower()
            line = " ".join(proc.info.get("cmdline") or []).replace("\\", "/").lower()
            if name.startswith("git") and needle in line:
                return True
        return False
    except ImportError:
        pass
    except Exception:                                                  # noqa: BLE001
        return True
    ps = getattr(seams, "ps", None)
    if ps is None:
        return True
    try:
        code, out = ps("Get-CimInstance Win32_Process -Filter \"Name='git.exe'\" "
                       "| Select-Object -ExpandProperty CommandLine")
    except Exception:                                                  # noqa: BLE001
        return True
    if code != 0:
        return True
    return any(needle in line.replace("\\", "/").lower() for line in out.splitlines())


def _clear_killed_locks(paths: list[Path], preexisting: set[Path], started_at: float,
                        repo: Path, seams) -> list[str]:
    """After a TIMEOUT that killed our own git tree: remove the lock files that
    appeared since the rebase began (absent before it, modified after it
    started) - and only when no other git process is alive in the repo, so a
    live writer's lock is never ours to remove."""
    fresh = []
    for path in paths:
        try:
            if path not in preexisting and path.exists() \
                    and path.stat().st_mtime >= started_at - 2:
                fresh.append(path)
        except OSError:
            continue
    if not fresh or _git_alive_in(repo, seams):
        return []
    cleared = []
    for path in fresh:
        try:
            path.unlink()
            cleared.append(path.name)
        except OSError:
            pass
    return cleared


def _on_branch(repo: Path, seams, branch_ref: str = "refs/heads/main") -> bool:
    code, out = seams.git(repo, "symbolic-ref", "-q", "HEAD")
    return code == 0 and out.strip() == branch_ref


def _recovery_hint(repo: Path) -> str:
    return (f"manual recovery: with no git process running in {repo}, delete the stale "
            f".git/index.lock and .git/HEAD.lock, then `git -C {repo} rebase --abort` "
            f"(and confirm `git -C {repo} status` shows branch main)")


def _bounded_rebase(repo: Path, settings, seams, onto: str) -> tuple[int, str]:
    """`git rebase <onto>` under REBASE_TIMEOUT_S, owning only what it starts.

    - A rebase already in progress is someone else's: FOREIGN_REBASE, nothing
      run, nothing touched.
    - On failure, `rebase --abort` runs only when a rebase state dir now exists
      that was absent before AND records our orig-head (we started it). The
      abort's exit code AND the resulting state (no rebase dir, HEAD on main)
      are checked: if the checkout was not restored the result is ABORT_FAILED
      with the manual recovery, never a quiet "aborted".
    - After a TIMEOUT (our own git tree was killed - the one way it leaves locks
      behind; an ordinary failure has already released its own, so any lock then
      present is another actor's) the killed git's locks are cleared FIRST -
      only those created since we began, and only with no other git process
      alive in the repo - and only then is the abort run: with index.lock still
      in place the abort cannot move HEAD back and the checkout stays mid-rebase
      on a detached HEAD (the 11:40 incident's shape)."""
    run_git = getattr(seams, "git_bounded", None) or git_bounded
    dirs = _git_dirs(repo, seams)
    for d in dirs:
        if _rebase_dir(d) is not None:
            return FOREIGN_REBASE, f"{_rebase_dir(d).name} exists in {d}"
    _, head_before = seams.git(repo, "rev-parse", "HEAD")
    head_before = head_before.strip()
    locks = _lock_paths(repo, seams)
    preexisting = {p for p in locks if p.exists()}
    started_at = time.time()
    code, out = run_git(repo, "rebase", onto, timeout=REBASE_TIMEOUT_S)
    if code == 0:
        return code, out
    notes, cleared, failed_abort = [], [], ""
    timed_out = code == TIMED_OUT
    if timed_out:
        cleared += _clear_killed_locks(locks, preexisting, started_at, repo, seams)
    for d in dirs:
        state_dir = _rebase_dir(d)
        if state_dir is None:
            continue
        if not _rebase_is_ours(state_dir, head_before):
            notes.append(f"{state_dir.name} is not ours - left in place")
            continue
        if timed_out and any(p.exists() and p not in preexisting for p in locks):
            # a lock we may not clear (another git process alive): an abort now
            # would fail or race that writer - leave it, and say so
            failed_abort = ("rebase timed out; a lock remains and another git process "
                            "may be alive in the repo, so the abort was not attempted; "
                            "checkout left mid-rebase")
            notes.append(failed_abort)
            continue
        a_code, a_out = run_git(repo, "rebase", "--abort", timeout=ABORT_TIMEOUT_S)
        notes.append(f"abort exit {a_code}{': ' + a_out if a_code else ''}")
        if timed_out:
            cleared += _clear_killed_locks(locks, preexisting, started_at, repo, seams)
        if a_code != 0 or _rebase_dir(d) is not None or not _on_branch(repo, seams):
            failed_abort = (f"rebase {'timed out' if timed_out else 'failed'} and the abort "
                            f"failed ({a_out or f'exit {a_code}'}); checkout left mid-rebase")
    tick._log(settings, f"update: rebase onto {onto[:12]} failed ({out or code}); "
                        + ("; ".join(notes) or "nothing to abort")
                        + (f"; cleared {', '.join(sorted(set(cleared)))}" if cleared else ""))
    if failed_abort:
        return ABORT_FAILED, f"{failed_abort}; {_recovery_hint(repo)}"
    return code, out


def _push_canonical(repo: Path, settings, seams, canon: str, push) -> tuple[bool, str, bool]:
    """Push HEAD to main on the canonical remote -> (ok, detail, via_publish).

    When canonical IS rfd62794 and the install has a [publish] url, the push
    goes through rfd_publish's audited ff-only leg (rfd62794 never takes a raw
    push from the pulse); otherwise a plain non-forced `git push <canon>`."""
    code, url = seams.git(repo, "remote", "get-url", canon)
    url = url.strip().splitlines()[0] if code == 0 and url.strip() else ""
    if url and rfd_publish.is_rfd_url(url, settings) and rfd_publish.publish_url(settings):
        result = rfd_publish.publish_main(repo, settings, actor="auto-update",
                                          git=seams.git, push=push, src_ref="HEAD")
        return bool(result.get("ok")), str(result.get("detail") or "refused"), True
    code, out = seams.git(repo, "push", canon, "HEAD:main")
    return code == 0, out or str(code), False


def _queue_bookkeeping(path: str) -> bool:
    return (path.startswith(BOOKKEEPING_PREFIX) or path.startswith(COVERAGE_PREFIX)
            or path == "STATUS.md")


def _announce_main(settings, repo: Path, remote: str, sha: str) -> None:
    """Tell fast-path peers main moved on `remote` - the stale-mirror fix: a
    peer judging main off its own mirror reads as false-red, so the push that
    advanced it announces the sha. Fire-and-forget; a failure never reaches
    the update result."""
    try:
        from directive_queue_mcp import relay
        relay.announce("main_advanced",
                       {"repo": Path(repo).name, "remote": remote, "sha": sha.strip(),
                        "suite": None},
                       log=lambda line: tick._log(settings, line))
    except Exception:
        pass


def _publish_queue_commits(repo: Path, settings, state: dict, seams, canon: str,
                           canon_sha: str) -> dict | None:
    """Rebase local queue-only commits onto canonical main and push them.

    `canon` is the resolved canonical remote and `canon_sha` its main, already
    proven to descend from the last-known canonical head - the rebase base is
    that sha, never a mirror's ref. Returns a result dict when run() must stop
    (real work sitting on main, or a rebase that would not apply), else None -
    nothing to publish, or published. Local queue commits are unpublished by
    construction, so the rebase rewrites nothing shared; a push failure is
    notified once per sha and run() still gets its fast-forward attempt.
    """
    base = f"{canon}/main"
    code, out = seams.git(repo, "rev-list", "--count", f"{base}..HEAD")
    ahead = int(out.strip() or 0) if code == 0 else 0
    if not ahead:
        return None
    code, out = seams.git(repo, "rev-list", "--merges", f"{base}..HEAD")
    merges = [line.strip() for line in out.splitlines() if line.strip()] if code == 0 else []
    if merges:
        _, sha = seams.git(repo, "rev-parse", "HEAD")
        _notify_once(state, seams, "blocked_at", sha, Message(
            sender=messages.sender_of(settings), category="alert",
            what="auto-update paused",
            affects=f"local main contains {len(merges)} merge commit(s) ahead of {base} - "
                    "not safe to rebase and republish as queue bookkeeping",
            reply=f"resolve by hand: fetch, confirm main matches {base}, or push the merge "
                  "through its own PR"))
        return {"skipped": "local commits include a merge - not queue-only"}
    _, sha = seams.git(repo, "rev-parse", "HEAD")
    code, diff = seams.git(repo, "diff", "--name-only", f"{base}...HEAD")
    files = [line.strip() for line in diff.splitlines() if line.strip()]
    if code != 0 or any(not _queue_bookkeeping(f) for f in files):
        _notify_once(state, seams, "blocked_at", sha, Message(
            sender=messages.sender_of(settings), category="alert",
            what="auto-update paused",
            affects="local commits on main touch more than queue bookkeeping",
            reply="push them or move them to a branch; update retries each pass"))
        return {"skipped": "local commits beyond queue bookkeeping"}
    # update.run takes no queue lock of its own, and the queue store commits and
    # pushes in this same checkout under QueueLock: take the SAME lock around the
    # rebase and the push, so two writers never race on the index or a ref (a
    # busy lock is "retry next pass", never a reason to break in).
    try:
        with _queue_lock(repo, seams):
            return _rebase_and_push(repo, settings, state, seams, canon, canon_sha,
                                    base, sha, ahead)
    except TimeoutError:
        tick._log(settings, "update: queue lock busy - queue commits stay local this pass")
        return {"skipped": "queue lock busy - another writer holds it; retry next pass"}


def _queue_lock(repo: Path, seams):
    """store.QueueLock for this checkout (the lock push_status takes); a
    `queue_lock(repo)` seam wins (tests). Waits at most QUEUE_LOCK_WAIT_S."""
    seam = getattr(seams, "queue_lock", None)
    if seam is not None:
        return seam(repo)
    from directive_queue_mcp import store
    return store.QueueLock(Path(repo), timeout=QUEUE_LOCK_WAIT_S)


def _rebase_and_push(repo: Path, settings, state: dict, seams, canon: str,
                     canon_sha: str, base: str, sha: str, ahead: int) -> dict | None:
    """The rebase and the pushes of _publish_queue_commits, run under the lock."""
    code, out = _bounded_rebase(repo, settings, seams, canon_sha)
    if code == FOREIGN_REBASE:
        _notify_once(state, seams, "foreign_rebase_at", sha, Message(
            sender=messages.sender_of(settings), category="alert",
            what="auto-update skipped: another actor's rebase is in progress",
            affects=f"{out} - left untouched, queue commits stay local",
            reply="it clears when that rebase finishes or is aborted; update retries each pass"))
        return {"skipped": "another actor's rebase is in progress - left untouched"}
    if code == ABORT_FAILED:
        _notify_once(state, seams, "rebase_failed_at", sha, Message(
            sender=messages.sender_of(settings), category="alert",
            what="auto-update: rebase failed and the abort failed - checkout left mid-rebase",
            affects=f"git rebase {base} ({canon_sha[:10]}): {out}",
            reply="the live checkout is NOT on main: recover it by hand (see affects); "
                  "update skips every pass until the rebase state is gone"))
        return {"error": f"rebase {base}: {out}"}
    if code != 0:
        _notify_once(state, seams, "rebase_failed_at", sha, Message(
            sender=messages.sender_of(settings), category="alert",
            what="auto-update could not publish queue commits",
            affects=f"git rebase {base} ({canon_sha[:10]}) failed: {out or code} - "
                    "no rebase left in progress by this pass",
            reply="the local commits need a hand - rebase or reset them yourself"))
        return {"error": f"rebase {base}: {out or f'exit {code}'}"}
    _, sha = seams.git(repo, "rev-parse", "HEAD")
    failed, advanced = [], []
    push = getattr(seams, "push", None) or pushing.push
    canon_ok, detail, via_publish = _push_canonical(repo, settings, seams, canon, push)
    if canon_ok:
        advanced.append(canon)
    else:
        failed.append(f"{canon}: {detail}")
    rfd_leg = bool(rfd_publish.publish_url(settings)) and not via_publish
    for remote in settings.pulse.push_remotes:
        url = remote.get("url") if isinstance(remote, dict) else remote
        gh_user = remote.get("gh_user") if isinstance(remote, dict) else None
        if rfd_publish.is_rfd_url(url, settings):
            rfd_leg = rfd_leg or not via_publish
            continue          # rfd62794 moves only through the publish tool, never a raw push
        ok, detail = push(repo, url, "HEAD:main", gh_user)
        if not ok:
            failed.append(f"{url}: {detail}")
        else:
            advanced.append(str(url))
    if rfd_leg and canon_ok:
        # The audited, ff-only rfd62794 leg. A refusal (upstream ahead) is a push
        # failure like any other - notified once below, retried next pass.
        result = rfd_publish.publish_main(repo, settings, actor="auto-update",
                                          git=seams.git, push=push, src_ref=base)
        if result.get("ok"):
            advanced.append("rfd62794")
        else:
            failed.append(f"rfd62794: {result.get('detail') or 'refused'}")
    for remote in advanced:
        _announce_main(settings, repo, remote, sha)
    if failed:
        _notify_once(state, seams, "push_failed_at", sha, Message(
            sender=messages.sender_of(settings), category="alert",
            what="queue bookkeeping commits could not be pushed",
            affects="push failed: " + "; ".join(failed),
            reply="they stay local; the next update pass retries the push"))
    tick._log(settings, f"update: published {ahead} queue commit(s) as {sha[:7]}")
    return None


def _update_target(settings, repo: Path, seams, canon: str) -> str:
    """The ref `main` fast-forwards to: `<canon>/main` when `auto_update` is the
    string "main", else the newest tag by creator date. A repo with no tags at
    all falls back to `<canon>/main` so a pre-release install still updates.
    `canon` is the resolved canonical remote, never a literal "origin"."""
    if settings.pulse.auto_update == "main":
        return f"{canon}/main"
    code, out = seams.git(repo, "for-each-ref", "refs/tags", "--sort=-creatordate",
                          "--format=%(refname:short)")
    if code == 0:
        for line in out.splitlines():
            if line.strip():
                return line.strip()
    return f"{canon}/main"
