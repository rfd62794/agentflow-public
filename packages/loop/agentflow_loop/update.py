"""Keep the live checkout - and the servers running its code - on the newest main.

Runs first inside the `liveness` level when `[pulse] auto_update` is on. The flow
pulse already fetched; this only fast-forwards `main` to its update target -
the newest release tag, or `<canonical>/main` when `auto_update = "main"` - runs
`uv sync` when dependency files moved, and bounces the scheduled servers so they
pick the new code up. It never fetches, resets, stashes or checks out -
`git merge --ff-only` is the one writer of main's history (plus the bounded
rebase of this checkout's own unpushed queue-bookkeeping commits), and it
refuses on its own when local edits would be overwritten.

`<canonical>` is resolved through reconcile.canonical_remote (the same helper
reconcile and merge use), never a literal `origin`: on an install whose
`origin` is a diverged fork, `origin/main` must never become a rebase
base or a fast-forward target. No canonical remote, a canonical main that does
not descend from the last-known canonical head (levels state
"update".canonical_head), or a target carrying commits canonical lacks: refuse,
notify once.

Every git, uv, PowerShell and notifier call goes through `seams`; tests drive the
whole thing with fakes. The real implementations at the bottom are wired into
`levels.default_seams()`.

An ff failure is reported once per distinct target sha, tracked in the
levels state under `"update"`: {"failed_at": "<sha>"}.

`devin_cli` is the same treatment for the Devin CLI binary itself: `devin update`
only *checks* on Windows (a running devin.exe cannot replace itself), so the
pulse - outside any devin process - runs the fixed install line through `ps`.
It updates the binary only; a running session picks the new one up at its next
launch.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

from agentflow_loop import messages, pushing, reconcile, rfd_publish, run_alive, tick
from agentflow_loop.messages import Message
from agentflow_loop.config import REPO_ROOT
from agentflow_loop.update_canonical import (  # noqa: F401 - re-exported API
    ABORT_FAILED, ABORT_TIMEOUT_S, FOREIGN_REBASE, QUEUE_LOCK_WAIT_S, REBASE_LOCKS, REBASE_TIMEOUT_S,
    TIMED_OUT, _bounded_rebase,
    _canonical_head, _clear_killed_locks, _contained_in_canonical, _lock_paths,
    BOOKKEEPING_PREFIX, COVERAGE_PREFIX, _announce_main, _publish_queue_commits,
    _queue_bookkeeping, _update_target, _notify_once, _push_canonical,
    _refuse_no_canonical, _repo_path, canonical_remote, git_bounded)

IN_PROGRESS = ("MERGE_HEAD", "rebase-merge", "rebase-apply")
SYNC_FILES = ("uv.lock", "pyproject.toml")
QUEUE_PREFIX = "packages/queue/"
CONFIRM_SLACK = timedelta(minutes=1)     # a LastRunTime may lag the real start a little

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

#: The installer `devin update` itself prints on Windows. Fixed in code on
#: purpose: a configurable install URL is a supply-chain hole.
DEVIN_INSTALL_COMMAND = "irm https://cli.devin.ai/install.ps1 | iex"
#: `devin update` hits the network; liveness runs every couple of minutes, so the
#: check is rate-limited in the levels state ("update".devin_checked_at).
DEVIN_CHECK_EVERY = timedelta(hours=6)
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b[()][0-9A-B]|\x1b[>=]")


def _confirmed_start(seams, name: str, now: datetime) -> bool:
    """start_task ran AND the task's LastRunTime says it really launched just now.

    A server whose restart can't be confirmed may still be serving the old code,
    which is the exact staleness this pass exists to remove - so it counts as a
    failure, not as restarted.
    """
    if not seams.start_task(name):
        return False
    seen = seams.task_started(name)
    return seen is not None and seen.timestamp() >= (now - CONFIRM_SLACK).timestamp()


def _mirror_push(repo: Path, settings, seams) -> None:
    """Mirror `main` and every local tag to each `push_remotes` entry after a
    successful update, best-effort: one log line per remote per ref-kind,
    failures logged, never raised.

    rfd62794 is never mirrored: it moves only through `agentflow publish`
    (rfd_publish) - audited and fast-forward-only. A leftover entry is skipped
    here and flagged by `agentflow doctor`."""
    push = getattr(seams, "push", None) or pushing.push
    for remote in settings.pulse.push_remotes:
        url = remote.get("url") if isinstance(remote, dict) else remote
        gh_user = remote.get("gh_user") if isinstance(remote, dict) else None
        if rfd_publish.is_rfd_url(url, settings):
            tick._log(settings, f"update: mirror push skipped for {url} - "
                              "rfd62794 moves only via `agentflow publish`")
            continue
        ok, detail = push(repo, url, "main:main", gh_user)
        tick._log(settings, f"update: mirror push main to {url}: {'ok' if ok else detail}")
        ok_t, detail_t = push(repo, url, "refs/tags/*:refs/tags/*", gh_user)
        tick._log(settings, f"update: mirror push tags to {url}: {'ok' if ok_t else detail_t}")


def run(settings, state: dict, now: datetime, seams) -> dict:
    repo = REPO_ROOT

    # Only on a clean footing: on main, no merge or rebase in progress.
    code, branch = seams.git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    if code != 0:
        return {"skipped": "git rev-parse failed"}
    if branch != "main":
        return {"skipped": f"on branch {branch}, not main"}
    for marker in IN_PROGRESS:
        code, path = seams.git(repo, "rev-parse", "--git-path", marker)
        if code == 0 and seams.exists(_repo_path(repo, path)):
            return {"skipped": f"{marker} present - a merge or rebase is in progress"}

    # The main-reconcile pass (spec 2026-10-04-main-reconcile section 3); gated,
    # dry-run by default, and never a reason to skip the publish/ff below.
    reconcile.maybe_run(settings, state, seams)

    # Every rebase base and ff target below is the CANONICAL remote's main,
    # resolved like reconcile/merge resolve it and proven to descend from the
    # last-known canonical head. No canonical, or a diverged one: refuse.
    canon = canonical_remote(settings, repo, seams)
    if canon is None:
        return _refuse_no_canonical(settings, state, seams)
    state.setdefault("update", {}).pop("no_canonical", None)
    canon_sha, stop = _canonical_head(repo, settings, state, seams, canon)
    if stop is not None:
        return stop

    # Queue status writes commit themselves on main; carry those unpublished
    # bookkeeping commits to the remote so the fast-forward below stays clean.
    stop = _publish_queue_commits(repo, settings, state, seams, canon, canon_sha)
    if stop is not None:
        return stop

    # The rfd62794 reconcile (Rfd_Publish_Tool section 4a): the pulse - never an
    # interactive session - merges a drifted upstream/main into org main and
    # pushes both remotes. It runs here, before the ff-only merge, so the
    # reconciled main lands on this checkout through the ordinary update path
    # and _publish_queue_commits never meets the merge as local queue work.
    rfd = rfd_publish.maybe_reconcile(repo, settings, state, seams, canonical=canon)
    if rfd and rfd.get("mirror_ahead"):
        _, osha = seams.git(repo, "rev-parse", "origin/main")
        _notify_once(state, seams, "mirror_ahead_at", osha.strip() or "origin/main", Message(
            sender=messages.sender_of(settings), category="alert",
            what="auto-update: the fork has commits canonical lacks",
            affects=f"origin/main is {rfd['mirror_ahead']} commit(s) ahead of {canon}/main - "
                    "not merged or published into canonical",
            reply=f"land that work on {canon} through a PR; the mirror catches up from there"))

    # Fast-forward only. The flow pulse fetched already; do not fetch here.
    target = _update_target(settings, repo, seams, canon)
    # The publish (or the rfd reconcile) may have moved canonical main forward
    # since it was read: re-read it - still bound to descend from the record.
    if rfd and rfd.get("reconciled"):
        # Org-primary installs only (canonical is NOT the publish remote - with
        # rfd62794 canonical the reconcile is just the mirror catching up and
        # never "reconciled"): land the reconciled main whatever the update
        # mode. Its push moved the canonical tracking ref, still bound to descend.
        target = f"{canon}/main"
    canon_sha, stop = _canonical_head(repo, settings, state, seams, canon)
    if stop is not None:
        return stop
    if not _contained_in_canonical(repo, seams, target, canon_sha):
        _, tsha = seams.git(repo, "rev-parse", target)
        _notify_once(state, seams, "not_canonical_at", tsha.strip() or target, Message(
            sender=messages.sender_of(settings), category="alert",
            what="auto-update refused a non-canonical target",
            affects=f"{target} carries commits {canon}/main ({canon_sha[:10]}) lacks - "
                    "main never fast-forwards onto mirror-only work",
            reply=f"land that work on {canon} first; update retries each pass"))
        return {"skipped": f"{target} is not contained in {canon}/main"}
    _, before = seams.git(repo, "rev-parse", "HEAD")
    code, out = seams.git(repo, "merge", "--ff-only", target)
    if code != 0:
        _, sha = seams.git(repo, "rev-parse", target)
        _notify_once(state, seams, "failed_at", sha, Message(   # marked once the notify left
            sender=messages.sender_of(settings), category="alert",
            what="auto-update could not fast-forward main",
            affects=f"git merge --ff-only {target} failed: {out or code}",
            reply="the checkout stays behind until it merges cleanly - fix it by hand"))
        tick._log(settings, f"update: ff-only merge to {sha[:7]} failed: {out}")
        return {"error": f"merge --ff-only {target}: {out or f'exit {code}'}"}

    _, after = seams.git(repo, "rev-parse", "HEAD")
    _mirror_push(repo, settings, seams)        # even on a no-op tick: receivers stay current
    if after == before:
        out = {"updated": False}
        if rfd is not None:
            out["rfd"] = rfd
        return out
    _, diff = seams.git(repo, "diff", "--name-only", before, after)
    files = [line.strip() for line in diff.splitlines() if line.strip()]

    queue_changed = any(f.startswith(QUEUE_PREFIX) for f in files)
    # The chat and web servers import the queue package too (queue replies, the queue page),
    # so a queue change restarts them like any other code change; only the MCP servers,
    # which belong to client sessions, are left to restart with their sessions.
    code_changed = any(f.startswith("packages/") for f in files)
    needs_sync = any(f in SYNC_FILES
                     or (f.startswith("packages/") and f.endswith("/pyproject.toml"))
                     for f in files)

    restarted, failed, synced = [], [], False
    if needs_sync:
        stopped = {name: seams.stop_task(name) for name in settings.pulse.tasks}
        code, out = seams.uv_sync(repo)
        synced = code == 0
        if not synced:
            messages.deliver(seams.notify, Message(
                sender=messages.sender_of(settings), category="alert",
                what="uv sync failed after the update",
                affects=f"{out or code}",
                reply="servers restarted anyway - run uv sync yourself if they misbehave"))
        for name in settings.pulse.tasks:      # start them even when the sync failed
            if stopped[name] and _confirmed_start(seams, name, now):
                restarted.append(name)
            else:
                failed.append(name)
    elif code_changed:
        for name in settings.pulse.tasks:
            if seams.stop_task(name) and _confirmed_start(seams, name, now):
                restarted.append(name)
            else:
                failed.append(name)

    if failed:
        messages.deliver(seams.notify, Message(
            sender=messages.sender_of(settings), category="alert",
            what="updated, but a server restart could not be confirmed",
            affects=f"not restarted: {', '.join(failed)} - they may still serve the old code",
            reply="liveness restarts a stopped task on its own; watch for it to come back"))
    if "AgentFlow Mailbox" in restarted:   # task_started proves launch; /health proves code
        from agentflow_loop import mailbox
        serving = mailbox.wait_for_commit(
            mailbox.serve_url(getattr(settings, "source", None)), after,
            getattr(seams, "hub_health", None) or mailbox.health,
            getattr(seams, "sleep", None))
        if serving == after:
            state.setdefault("update", {}).pop("hub_restart_unconfirmed", None)
        else:
            _notify_once(state, seams, "hub_restart_unconfirmed", after, Message(
                sender=messages.sender_of(settings), category="alert",
                what="Mailbox task restart unconfirmed: hub still serving "
                     f"{serving[:10] or 'nothing'} (expected {after[:10]})",
                reply="restart the AgentFlow Mailbox task by hand"))
    tasks = state.setdefault("tasks", {})
    for name in restarted:                     # liveness must not "start" them again
        tasks[name] = now.isoformat()
    if queue_changed:
        tick._log(settings, "update: queue code changed - MCP servers restart with their sessions")
    tick._log(settings, f"update: {before[:7]}..{after[:7]}, {len(files)} files, "
                        f"sync={needs_sync}, restarted={restarted}")
    out = {"updated": True, "from": before, "to": after,
           "synced": synced, "restarted": restarted}
    if rfd is not None:
        out["rfd"] = rfd
    return out


# --- devin_cli: keep the Devin CLI binary itself current ---------------------------


def _iso(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _devin_version(seams, exe: str) -> str:
    """`devin --version` -> "devin 3000.10.31 (b98cc431)" -> "3000.10.31", or ""."""
    code, out = seams.devin(exe, "--version")
    if code != 0:
        return ""
    match = re.search(r"devin\s+([0-9][\w.\-]*)", out)
    if match:
        return match.group(1)
    lines = [line for line in out.splitlines() if line.strip()]
    return lines[0].strip() if lines else ""


def _installer_latest(exe: str) -> str:
    """The version the official installer last recorded as latest, or "".

    The `irm | iex` installer writes `<cli>/cached_version.json` ({"latest": ...})
    beside `bin/` on every run. Observed 2026-09-27/28 on cleanroom: `devin update`
    printed "To update, run: ..." while that file said latest == the installed
    3000.11.3, so every install was a no-op and the step alerted every 6 hours on
    a CLI that was current. The installer's cache is its own word on whether there
    was anything to do; an unreadable cache reads as "" and changes nothing."""
    path = exe if os.path.isabs(exe) else shutil.which(exe)
    if not path:
        return ""
    cache = Path(path).resolve().parent.parent / "cached_version.json"
    try:
        return str(json.loads(cache.read_text(encoding="utf-8")).get("latest") or "")
    except (OSError, ValueError, AttributeError):
        return ""


#: The process scan `_devin_run_live` runs beside the runs.jsonl check: an
#: interactive devin session (a terminal, an ACP session) holds devin.exe open
#: with no run record, and installing over it fails mid-write - which is where
#: the ~70/day install-failure storm came from.
_DEVIN_PROC_SCAN = ("Get-CimInstance Win32_Process -Filter \"Name like 'devin%'\" "
                    "| Select-Object ProcessId,Name | ConvertTo-Json")


def _devin_processes(seams) -> list[int]:
    """Pids of live `devin*` processes, via the ps seam; [] when the scan cannot run
    or returns nothing - an unreadable process list reads as 'no devin running',
    same as an unreadable runs.jsonl."""
    try:
        code, out = seams.ps(_DEVIN_PROC_SCAN)
    except Exception:
        return []
    if code != 0 or not (out or "").strip():
        return []
    try:
        data = json.loads(out)
    except ValueError:
        return []
    pids = []
    for row in data if isinstance(data, list) else [data]:
        if not isinstance(row, dict):
            continue
        try:
            pid = int(row.get("ProcessId") or 0)
        except (TypeError, ValueError):
            continue
        if pid:
            pids.append(pid)
    return pids


def _devin_run_live(seams) -> bool:
    """A devin run is alive: its runs.jsonl record names a live pid, OR the
    process list shows a devin* process at all.

    A live run holds devin.exe open, so installing would fail mid-write anyway.
    Interactive sessions leave no record - the process scan is what sees them.
    """
    try:
        records = seams.last_runs() or {}
    except Exception:
        records = {}
    for record in records.values():
        if not str(record.get("agent", "")).startswith("devin"):
            continue
        if run_alive.run_alive(record, pid_check=seams.pid_alive):
            return True
    return bool(_devin_processes(seams))


def devin_cli(settings, state: dict, now: datetime, seams) -> dict:
    """The liveness step that keeps `settings.devin_cli` itself current.

    Check phase: `devin update` (through the `devin` seam). Observed verbatim on
    2026-09-21, v3000.10.31, update available: an ANSI spinner ("Checking for
    updates...") then `◆ To update, run: irm https://cli.devin.ai/install.ps1 | iex`,
    exit 0 - it cannot install over its own running exe. The binary also carries
    "Already on the latest version"/"You are already on the latest version." for
    the current case and "Auto-update is not available for this installation." for
    externally managed installs (both read as current here). `devin --version`
    prints `devin <ver> (<commit>)`, used for the before/after report.

    Install phase: the fixed DEVIN_INSTALL_COMMAND through `ps`, only when the
    check says an update exists AND no dispatched devin run is live (the exe is
    locked while one runs). Never --force. A broken install is exactly what
    Robert needs to hear about, so success and failure both notify; a repeated
    failure is announced once per target version like the ff-failure debounce.
    """
    seen = state.setdefault("update", {})
    failed_at = _iso(seen.get("devin_install_failed_at"))
    if failed_at is not None and now - failed_at < DEVIN_CHECK_EVERY:
        return {"skipped": f"install failed {seen['devin_install_failed_at']}"}
    checked = _iso(seen.get("devin_checked_at"))
    if checked is not None and now - checked < DEVIN_CHECK_EVERY:
        return {"skipped": f"checked {seen['devin_checked_at']}"}
    seen["devin_checked_at"] = now.isoformat()   # a failed check still counts

    exe = getattr(settings, "devin_cli", "") or "devin"
    code, out = seams.devin(exe, "update")
    text = _ANSI.sub("", out or "")
    if code != 0:
        tick._log(settings, f"devin_cli: devin update failed: {out or code}")
        return {"error": f"devin update: {out or f'exit {code}'}"}
    if "To update, run:" not in text:
        low = text.lower()
        if "latest version" in low or "up to date" in low or "auto-update" in low:
            return {"skipped": "current"}
        tick._log(settings, f"devin_cli: unrecognised devin update output: {text[:200]}")
        return {"error": f"unrecognised devin update output: {text[:200]}"}

    if _devin_run_live(seams):
        return {"skipped": "devin run in flight"}

    match = re.search(r"Latest:\s*([0-9][\w.\-]*)", text)
    latest = match.group(1) if match else ""
    before = _devin_version(seams, exe)
    code, out = seams.ps(DEVIN_INSTALL_COMMAND)
    after = _devin_version(seams, exe)
    if code == 0 and after and after == before and _installer_latest(exe) == after:
        # `devin update` said an update existed; the installer it told us to run
        # says the installed version is the latest. The check was a false positive.
        tick._log(settings, f"devin_cli: check said update, installer says {after} is latest")
        return {"skipped": "current (installer latest)", "version": after}
    if code != 0 or not after or after == before:
        detail = (out or f"exit {code}") if code != 0 else \
            ("version unreadable after install" if not after
             else f"version still {after} after install")
        # A failed install gets its own backoff, not just the routine check's:
        # the next attempt is no sooner than DEVIN_CHECK_EVERY from the failure.
        seen["devin_install_failed_at"] = now.isoformat()
        _notify_once(state, seams, "devin_install_failed", latest or before or "unknown",
                     Message(sender=messages.sender_of(settings), category="alert",
                             what="devin cli install failed",
                             affects=f"{before or '?'} -> {latest or '?'}: {detail}",
                             reply="re-run the installer by hand when no devin run is live"))
        tick._log(settings, f"devin_cli: install failed: {detail}")
        return {"error": f"install: {detail}", "from": before, "to": after}

    messages.deliver(seams.notify, Message(
        sender=messages.sender_of(settings), category="fyi",
        what=f"devin cli {before or '?'} -> {after}"))
    tick._log(settings, f"devin_cli: {before} -> {after}")
    return {"updated": True, "from": before, "to": after}


# --- the machine-touching defaults; tests replace every one ----------------------


def exists(path) -> bool:
    return Path(path).exists()


def uv_sync(repo: Path) -> tuple[int, str]:
    """The port's `uv_sync(repo)` surface - locked-exe retry lives in
    agentflow_loop.uv_sync (WP5); this signature is pinned by the port
    contract, so the seam stays one call deep."""
    from agentflow_loop import uv_sync as _uv
    return _uv.sync(repo)


def stop_task(name: str) -> bool:
    """Stop the task, then kill whatever its action left running.

    The venv's pythonw is only a launcher: the real server is a child interpreter
    with the same command line, which Stop-ScheduledTask alone leaves behind.
    """
    cmd = (f"$a = (Get-ScheduledTask -TaskName '{name}').Actions[0].Arguments; "
           f"Stop-ScheduledTask -TaskName '{name}'; "
           "if ($a) { Get-CimInstance Win32_Process | Where-Object "
           "{ $_.CommandLine -and $_.CommandLine.Contains($a) } | ForEach-Object "
           "{ Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue } }")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command", cmd],
                           capture_output=True, text=True, timeout=60,
                           stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


def task_started(name: str) -> datetime | None:
    """When the task last launched ('o' format parses cleanly), or None."""
    cmd = (f"$t = (Get-ScheduledTask -TaskName '{name}' | Get-ScheduledTaskInfo).LastRunTime; "
           "if ($t) { $t.ToString('o') }")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command", cmd],
                           capture_output=True, text=True, timeout=30,
                           stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0 or not r.stdout.strip():
        return None
    try:
        return datetime.fromisoformat(r.stdout.strip())
    except ValueError:
        return None


def ps(command: str) -> tuple[int, str]:
    """One `powershell -NoProfile -Command` call -> (exit code, output); (-1, "")
    when it cannot run at all. The devin-cli install line goes through here."""
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command", command],
                           capture_output=True, text=True, timeout=600,
                           stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""
    return r.returncode, (r.stdout + r.stderr).strip()


def devin(exe: str, *args) -> tuple[int, str]:
    """One devin CLI call (`settings.devin_cli`) -> (exit code, output); (-1, "")
    when the exe is missing or the call times out."""
    try:
        r = subprocess.run([exe, *args], capture_output=True, text=True,
                           timeout=120, stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""
    return r.returncode, (r.stdout + r.stderr).strip()
