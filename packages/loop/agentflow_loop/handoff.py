"""Handing this install's AgentFlow work to a peer when the machine goes dark.

Three entry points, all reached from the flow level or the CLI:

- `autosave` (every flow): push each in-progress AgentFlow directive branch to
  every `[collective] publish_remotes` entry whose copy lacks commits, so a run's
  progress is off the machine within one flow of being committed.
- `handoff` (`agentflow handoff`): the graceful "I'm shutting down" - commit a
  dirty worktree's changes as `WIP (handoff <date>): not verified`, push the
  branch, optionally end the run's process (`--stop`), then move the directive
  In progress -> Blocked with a note naming the peer to continue on, and publish
  the collective status at once so the peer sees it.
- `takeover` (flow level, `[collective] takeover = true`): for a peer whose
  status document is older than `takeover_minutes` (default 45) or that lists a
  directive as handed off, fetch the directive's branch, create the local branch
  from the remote so the dispatcher can reuse it, and requeue the directive
  Blocked -> Queued -> Approved under the tick's one auto-retry edge. If the
  queue refuses, the install is told once per reason, not every flow.

Only AgentFlow directives ever move between machines (collective spec C2:
personal and team repos never cross). Every machine-touching call - git, push,
pid checks, process stops, queue writes, peer document reads - goes through
`seams` so tests fake them all. Never a force-push, reset, stash or rebase.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import collective, messages, peers, pushing
from agentflow_loop.messages import Message
from agentflow_loop.run_alive import run_alive

TAKEOVER_MINUTES_DEFAULT = 45
HANDOFF_ACTOR = "agentflow-handoff"
# The queue's one non-human requeue edge (queue_block._auto_retry): the marker
# note plus actor agentflow-tick, at most once per directive. A takeover IS the
# marked retry - a machine died mid-run - so it deliberately spends the same
# once-only edge rather than opening a second one.
TAKEOVER_ACTOR = "agentflow-tick"
AUTO_RETRY_PREFIX = "auto-retry 1/1:"
STATE_FILE = "handoff.json"
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


# --- the machine-touching defaults; tests replace this whole namespace ---------


def _stop_pid(pid: int) -> bool:
    """End a dispatch process and its children; False when it cannot be done."""
    try:
        if os.name == "nt":
            r = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                               capture_output=True, timeout=30,
                               stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
            return r.returncode == 0
        os.kill(pid, signal.SIGTERM)
        return True
    except (OSError, subprocess.TimeoutExpired):
        return False


def _worktrees_root() -> Path:
    from directive_queue_mcp import config as queue_config
    return queue_config.WORKTREES_ROOT


def _set_status(repo, file, status, expected, *, note=None, actor=None):
    from directive_queue_mcp import service
    return service.set_status(repo, file, status, expected, note=note,
                              actor=actor or TAKEOVER_ACTOR)


def default_seams() -> SimpleNamespace:
    base = dict(vars(collective.default_seams()))
    base.update(stop_pid=_stop_pid, worktrees_root=_worktrees_root,
                set_status=_set_status,
                peers_cached=lambda settings, now: peers.cached(settings, now))
    return SimpleNamespace(**base)


def _all_seams(seams) -> SimpleNamespace:
    merged = dict(vars(default_seams()))
    if seams is not None:
        merged.update(vars(seams))
    return SimpleNamespace(**merged)


def _log(settings, line: str) -> None:
    from agentflow_loop import tick
    tick._log(settings, line)


# --- shared helpers --------------------------------------------------------------


def _remotes(coll: dict) -> list[tuple[str, str | None]]:
    """publish_remotes entries as (url, gh_user) pairs, same shape collective uses."""
    out = []
    for r in coll.get("publish_remotes") or []:
        url = r.get("url") if isinstance(r, dict) else r
        gh_user = r.get("gh_user") if isinstance(r, dict) else None
        if url:
            out.append((str(url), gh_user))
    return out


def _peer_label(coll: dict) -> str:
    for spec in coll.get("peers") or []:
        if isinstance(spec, dict):
            return str(spec.get("label") or spec.get("install") or "the peer install")
    return "the peer install"


def _mine(d, settings, last_runs) -> dict | None:
    """The run record when `d` is an AgentFlow directive In progress that this
    install dispatched; None otherwise (C2: only AgentFlow work can move)."""
    repo = str(getattr(d, "repo", "") or "")
    path = getattr(d, "path", None)
    if repo.lower() != "agentflow" or path is None:
        return None
    if repo in getattr(settings, "protected", ()):
        return None
    if getattr(d, "queue_label", None) != "In progress":
        return None
    from directive_queue_mcp import scanner
    return last_runs.get((repo.lower(), scanner.queue_name(path).lower()))


def _remote_lacks(repo_root: Path, branch: str, local_sha: str, url: str, seams) -> str:
    """'push' when the remote's copy of `branch` is missing or strictly behind,
    'current' when it already holds the tip, 'diverged' when a plain push could
    only fail (never forced), 'unknown' when the remote cannot be read at all."""
    code, out = seams.git(repo_root, "ls-remote", url, f"refs/heads/{branch}")
    if code != 0:
        return "unknown"                     # unreadable - let the push report it
    remote_sha = out.split()[0] if out.split() else ""
    if not remote_sha:
        return "push"                        # the remote has no such branch
    if remote_sha == local_sha:
        return "current"
    code, _ = seams.git(repo_root, "merge-base", "--is-ancestor", remote_sha, branch)
    return "push" if code == 0 else "diverged"


def _announce_branch(repo_root: Path, branch: str, sha: str, url: str) -> None:
    """Tell fast-path peers a directive branch just landed on `url` - the push
    the laptop's autosave makes is exactly what the Tower could not see
    (2026-09-23 split-publish incident). Fire-and-forget."""
    try:
        from directive_queue_mcp import relay
        relay.announce("branch_published",
                       {"repo": repo_root.name, "branch": branch, "sha": sha,
                        "remote": url})
    except Exception:
        pass


def _push_branch(repo_root: Path, branch: str, remotes, seams) -> tuple[list, list, list]:
    """Push `branch` to every remote whose copy lacks commits.

    Returns (pushed urls, [(url, detail) failures], verdicts) where a remote the
    push was skipped for appears in verdicts as (url, 'current'|'diverged').
    """
    pushed, failed, verdicts = [], [], []
    code, out = seams.git(repo_root, "rev-parse", branch)
    local_sha = out.strip() if code == 0 else ""
    if not local_sha:
        return pushed, [(u, "no local branch") for u, _ in remotes], verdicts
    for url, gh_user in remotes:
        verdict = _remote_lacks(repo_root, branch, local_sha, url, seams)
        if verdict in ("current", "diverged"):
            verdicts.append((url, verdict))
            continue
        ok, detail = seams.push(repo_root, url,
                                f"refs/heads/{branch}:refs/heads/{branch}", gh_user)
        if ok:
            pushed.append(url)
            _announce_branch(repo_root, branch, local_sha, url)
        else:
            failed.append((url, detail))
    return pushed, failed, verdicts


# --- autosave ----------------------------------------------------------------------


def autosave(settings, now: datetime | None = None, seams=None) -> dict:
    """Push this install's in-progress AgentFlow directive branches to the
    publish remotes - but only the ones holding commits the remote lacks."""
    now = now or datetime.now()
    seams = _all_seams(seams)
    out = {"pushed": [], "current": [], "failed": [], "skipped": []}
    remotes = _remotes(getattr(settings, "collective", None) or {})
    if not remotes:
        return out
    try:
        last = seams.last_runs() or {}
    except Exception:
        last = {}
    for d in seams.scan(settings.workspace) or []:
        if _mine(d, settings, last) is None:
            continue
        from directive_queue_mcp import scanner
        name, branch = scanner.queue_name(d.path), getattr(d, "branch", None)
        if not branch:
            out["skipped"].append(f"{name}: no branch recorded")
            continue
        repo_root = Path(settings.workspace) / d.repo
        pushed, failed, verdicts = _push_branch(repo_root, branch, remotes, seams)
        out["pushed"] += [f"{name} -> {u}" for u in pushed]
        out["current"] += [f"{name} -> {u}" for u, v in verdicts if v == "current"]
        out["skipped"] += [f"{name} -> {u}: diverged" for u, v in verdicts if v == "diverged"]
        out["failed"] += [f"{name} -> {u}: {detail}" for u, detail in failed]
        for url, detail in failed:
            _log(settings, f"autosave: push of {branch} to {url} failed: {detail}")
    return out


# --- handoff (the `agentflow handoff` command) --------------------------------------


def _commit_wip(repo_name: str, branch: str, now: datetime, seams,
                message: str | None = None, exclude: tuple[str, ...] = ()) -> str:
    """Commit the run worktree's uncommitted changes: 'committed', 'clean',
    'no-worktree' or 'failed'. `message` overrides the handoff WIP text -
    smart-kill's autosave reuses this same mechanism rather than duplicating
    the git calls. `exclude` names pathspecs the `git add` must not stage -
    git's own `:!<pattern>` exclude magic on the add call (the tick's dead-run salvage
    uses it to leave a stray `nul` file and `.devin-scratch/` behind)."""
    worktree = seams.worktrees_root() / f"{repo_name}--{branch.split('/', 1)[-1]}"
    if not worktree.is_dir():
        return "no-worktree"
    code, out = seams.git(worktree, "status", "--porcelain")
    if code != 0 or not out.strip():
        return "clean"
    if exclude:
        code, out = seams.git(worktree, "add", "-A", "--", ".",
                              *(f":!{e}" for e in exclude))
    else:
        code, out = seams.git(worktree, "add", "-A")
    if code == 0:
        code, out = seams.git(worktree, "commit", "-m",
                              message or f"WIP (handoff {now:%Y-%m-%d}): not verified")
    return "committed" if code == 0 else "failed"


def _handoff_lines(out: dict) -> list[str]:
    lines = []
    for e in out["handed"]:
        bits = [e["branch"] + (f"@{e['sha']}" if e["sha"] else "")]
        if e["wip"]:
            bits.append("WIP committed")
        if e["stopped"]:
            bits.append("run stopped")
        if e["pushed"]:
            bits.append("pushed -> " + ", ".join(e["pushed"]))
        elif e["current"]:
            bits.append("already on the remote")
        lines.append(f"handed off {e['file']}: " + "; ".join(bits))
    lines += [f"NOT handed off: {err}" for err in out["errors"]]
    return lines or ["nothing to hand off"]


def handoff(settings, now: datetime | None = None, stop: bool = False,
            seams=None) -> dict:
    """Commit, push and Block every in-progress AgentFlow directive this install
    dispatched, then publish the status document so the peer can take over."""
    now = now or datetime.now()
    seams = _all_seams(seams)
    coll = getattr(settings, "collective", None) or {}
    remotes = _remotes(coll)
    peer = _peer_label(coll)
    try:
        last = seams.last_runs() or {}
    except Exception:
        last = {}
    out = {"handed": [], "errors": [], "published": False}
    for d in seams.scan(settings.workspace) or []:
        rec = _mine(d, settings, last)
        if rec is None:
            continue
        from directive_queue_mcp import scanner
        name, branch = scanner.queue_name(d.path), getattr(d, "branch", None)
        if not branch:
            out["errors"].append(f"{name}: no branch recorded; cannot hand off")
            continue
        repo_root = Path(settings.workspace) / d.repo
        wip = _commit_wip(d.repo, branch, now, seams)
        if wip == "failed":
            _log(settings, f"handoff: WIP commit in {name}'s worktree failed")
        code, sha = seams.git(repo_root, "rev-parse", "--short", branch)
        sha = sha.strip() if code == 0 else ""
        pushed, failed, verdicts = _push_branch(repo_root, branch, remotes, seams)
        stopped = False
        try:
            pid = int(rec.get("pid", 0))
        except (TypeError, ValueError):
            pid = 0
        if stop and pid and run_alive(rec, pid_check=seams.pid_alive):
            stopped = bool(seams.stop_pid(pid))
        entry = {"file": name, "branch": branch, "sha": sha,
                 "wip": wip == "committed", "pushed": pushed, "stopped": stopped,
                 "current": [u for u, v in verdicts if v == "current"],
                 "failed": [u for u, _ in failed], "blocked": False}
        if failed:
            # Blocking on a branch that never left the machine would strand the
            # work: the peer's note would name a branch it cannot fetch.
            detail = "; ".join(f"{u}: {dt}" for u, dt in failed)
            out["errors"].append(f"{name}: push failed ({detail}); left In progress")
            _log(settings, f"handoff: {name} push failed: {detail}")
            continue
        result = seams.set_status(
            d.repo, name, "Blocked", "In progress",
            note=f"handoff: continue on {peer} from {branch} ({sha})",
            actor=HANDOFF_ACTOR)
        if "error" in result:
            out["errors"].append(f"{name}: Blocked refused: {result['error']}")
            continue
        entry["blocked"] = True
        out["handed"].append(entry)
    if coll.get("enabled"):
        try:
            pub = collective.publish_if_changed(settings, now, seams)
            out["published"] = bool(pub.get("published"))
        except Exception as exc:
            _log(settings, f"handoff: status publish failed: {exc}")
            out["errors"].append(f"status publish failed: {exc}")
    out["lines"] = _handoff_lines(out)
    return out


# --- takeover (the receiving install's side) ----------------------------------------


def _load_state(state_dir) -> dict:
    try:
        data = json.loads((Path(state_dir) / STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    return data if isinstance(data, dict) else {}


def _save_state(state_dir, state: dict) -> None:
    path = Path(state_dir) / STATE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(state, indent=1, sort_keys=True) + "\n")
    os.replace(tmp, path)


def _default_branch(repo_root: Path, seams) -> str:
    code, out = seams.git(repo_root, "symbolic-ref", "--short",
                          "refs/remotes/origin/HEAD")
    if code == 0 and "/" in out:
        return out.strip().split("/", 1)[1]
    for cand in ("main", "master"):
        if seams.git(repo_root, "rev-parse", "--verify", "-q",
                     f"refs/heads/{cand}")[0] == 0:
            return cand
    return "main"


def _remote_state(repo_root: Path, name: str, base: str | None, seams):
    """The directive's queue block as origin's default branch holds it; None when
    unreadable (fetch/show failure, missing file, no block). Fail-closed data:
    the caller treats None as 'cannot prove handed off'."""
    base = base or _default_branch(repo_root, seams)
    code, out = seams.git(repo_root, "show", f"origin/{base}:docs/directives/{name}")
    if code != 0 or not out:
        return None
    from directive_queue_mcp import queue_block as qb
    return qb.parse(out)


def _ensure_branch(repo_root: Path, branch: str, seams) -> str:
    """'exists' | 'created' (from origin/<branch>) | 'missing' | 'failed'."""
    code, _ = seams.git(repo_root, "rev-parse", "--verify", "-q",
                        f"refs/heads/{branch}")
    if code == 0:
        return "exists"
    code, _ = seams.git(repo_root, "rev-parse", "--verify", "-q",
                        f"refs/remotes/origin/{branch}")
    if code != 0:
        return "missing"
    code, _ = seams.git(repo_root, "branch", branch, f"origin/{branch}")
    return "created" if code == 0 else "failed"


def _requeue(repo: str, name: str, local_status: str | None, note: str,
             label: str, seams) -> dict:
    """Drive the directive back to Approved under the tick's auto-retry edge.
    A local In progress is Blocked first - the peer's run is dead or stopping,
    and its Blocked write may never have reached this checkout."""
    if local_status == "In progress":
        res = seams.set_status(repo, name, "Blocked", "In progress",
                               note=f"takeover: {label} went quiet; continuing here",
                               actor=TAKEOVER_ACTOR)
        if "error" in res:
            return res
        local_status = "Blocked"
    if local_status == "Blocked":
        res = seams.set_status(repo, name, "Queued", "Blocked", note=note,
                               actor=TAKEOVER_ACTOR)
        if "error" in res:
            return res
        local_status = "Queued"
    if local_status == "Queued":
        return seams.set_status(repo, name, "Approved", "Queued", note=note,
                                actor=TAKEOVER_ACTOR)
    if local_status == "Approved":
        return {"status": "Approved"}        # already queued up; the dispatcher takes it
    return {"error": f"local status is {local_status or 'none'}; cannot requeue"}


def takeover(settings, now: datetime | None = None, seams=None, notify=None) -> dict:
    """Pick up the AgentFlow work of a peer whose status document has gone stale
    or that handed a directive off: fetch the branch, recreate it locally and
    requeue the directive so this install's dispatcher continues it."""
    now = now or datetime.now()
    seams = _all_seams(seams)
    coll = getattr(settings, "collective", None) or {}
    try:
        minutes = float(coll.get("takeover_minutes") or TAKEOVER_MINUTES_DEFAULT)
    except (TypeError, ValueError):
        minutes = TAKEOVER_MINUTES_DEFAULT
    out = {"taken": [], "skipped": [], "refused": [], "errors": []}
    try:
        from directive_queue_mcp import scanner as _qscanner
        local = {_qscanner.queue_name(d.path).lower(): d
                 for d in seams.scan(settings.workspace) or []
                 if str(getattr(d, "repo", "") or "").lower() == "agentflow"
                 and getattr(d, "path", None) is not None
                 and getattr(d, "repo", "") not in getattr(settings, "protected", ())}
        last = seams.last_runs() or {}
    except Exception as exc:
        out["errors"].append(f"queue unavailable: {exc}")
        return out
    state = _load_state(settings.state_dir)
    refusals = {}
    fetched = set()
    for entry in seams.peers_cached(settings, now) or []:
        doc = entry.get("doc") if isinstance(entry, dict) else None
        if not isinstance(doc, dict):
            continue                       # unreadable doc proves nothing: fail closed
        label = str(doc.get("label") or entry.get("install") or "peer")
        age = peers._age_s(doc.get("updated_at"), now)
        stale = age is not None and age > minutes * 60
        queue = doc.get("queue") if isinstance(doc.get("queue"), dict) else {}
        af = queue.get("agentflow") if isinstance(queue.get("agentflow"), dict) else {}
        live = {str(r.get("file")) for r in
                (doc.get("runs") or {}).get("agentflow") or [] if isinstance(r, dict)}
        candidates = [str(n) for status in ("In progress", "Blocked")
                      for n in af.get(status) or []]
        for name in candidates:
            d = local.get(name.lower())
            if d is None:
                out["skipped"].append(f"{name}: not a local AgentFlow directive")
                continue
            # The document's liveness claim is trusted only while fresh: on a
            # stale doc it is exactly why we are looking. A fresh doc showing the
            # run alive means the peer is still on it - never take that.
            if not stale and name in live:
                out["skipped"].append(f"{name}: {label}'s doc still shows the run alive")
                continue
            # And never seize a directive this install itself has running.
            rec = last.get(("agentflow", name.lower()))
            try:
                alive_here = bool(rec) and run_alive(rec, pid_check=seams.pid_alive)
            except (TypeError, ValueError):
                alive_here = False
            if alive_here:
                out["skipped"].append(f"{name}: a live run on this install owns it")
                continue
            repo_root = Path(settings.workspace) / d.repo
            if d.repo not in fetched:
                seams.git(repo_root, "fetch", "origin")
                fetched.add(d.repo)
            remote = _remote_state(repo_root, name, getattr(d, "base_branch", None), seams)
            remote_status = remote.status if remote is not None else None
            handed_off = bool(remote is not None and remote.log
                              and "handoff:" in remote.log[-1])
            doc_status = next((status for status in ("In progress", "Blocked")
                               if name in (af.get(status) or [])), None)
            status = remote_status or doc_status
            eligible = (status == "In progress" and stale) or \
                       (status in ("In progress", "Blocked") and handed_off)
            if not eligible:
                out["skipped"].append(f"{name}: {label} doc shows {doc_status}, no handoff")
                continue
            branch = ((remote.branch if remote is not None else None)
                      or getattr(d, "branch", None)
                      or _fallback_branch(d.repo, name))
            created = _ensure_branch(repo_root, branch, seams)
            note = f"{AUTO_RETRY_PREFIX} takeover from {label}: {name} on {branch}"
            res = _requeue(d.repo, name, getattr(d, "queue_label", None), note, label, seams)
            if "error" in res:
                reason = res["error"]
                out["refused"].append(f"{name}: {reason}")
                refusals[name] = reason
                continue
            suffix = "" if created in ("exists",) else f", branch {created}"
            out["taken"].append(f"{name} ({branch}{suffix})")
    new = {k: v for k, v in refusals.items() if state.get("refusals", {}).get(k) != v}
    if new:
        if notify is None:
            notify = _notifier(settings, seams)
        try:
            messages.deliver(notify, Message(
                sender=messages.sender_of(settings), category="alert",
                what="takeover refused",
                affects="; ".join(f"{k} - {v}" for k, v in new.items()),
                reply="the peer's work stays with it until the refusal clears"))
        except Exception as exc:
            _log(settings, f"takeover: notify failed: {exc}")
    state["refusals"] = refusals
    _save_state(settings.state_dir, state)
    return out


def _fallback_branch(repo: str, name: str) -> str:
    """The branch a dispatch of this directive would have used, when no branch is
    recorded anywhere - so the requeue points the dispatcher at the same name."""
    from directive_queue_mcp import worktree
    return worktree.branch_name(repo, name)


# --- resume brief: lives in handoff_brief.py, re-exported for the old import paths ----
from agentflow_loop.handoff_brief import (  # noqa: E402,F401
    RESUME_CAP, _install_actors, _queue_today, _transcript, resume_brief)


def _notifier(settings, seams):
    notifier = None

    def notify(text: str, urgent: bool = False, message=None):
        nonlocal notifier
        if notifier is None:
            notifier = seams.notifier(settings)
        if message is not None:
            return messages.deliver(notifier.notify, message, urgent=urgent)
        return notifier.notify(text)

    return notify
