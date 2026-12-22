"""git_locks: the stranded-git-lock proof + reap, its janitor kind, and the relay
fetch's one retry - all against tmp_path fake git dirs and injected process
tables. No test touches a real repository's .git or spawns a real git fetch."""

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import git_locks, janitor
from agentflow_loop import mailbox_relay as mr

NOW = datetime(2026, 10, 8, 15, 0, 0, tzinfo=timezone.utc)


def lock_file(path: Path, age_s: float = 300, content: str = "d" * 40 + "\n") -> Path:
    """An existing lock file whose mtime is `age_s` before NOW."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    t = (NOW - timedelta(seconds=age_s)).timestamp()
    os.utime(path, (t, t))
    return path


def proc(pid, name, age_s, cmdline=""):
    return {"pid": pid, "ppid": 0, "name": name, "cmdline": cmdline,
            "created": (NOW - timedelta(seconds=age_s)).timestamp()}


# --- ownerless: the proof --------------------------------------------------------


def test_ownerless_keeps_a_young_lock(tmp_path):
    lock = lock_file(tmp_path / ".git" / "index.lock", age_s=60)   # < MIN_AGE_S
    assert git_locks.ownerless(lock, NOW, []) is None              # silent keep
    procs = [proc(9, "svchost.exe", 9999)]
    assert git_locks.ownerless(lock, NOW, procs) is None


def test_ownerless_keeps_a_lock_an_older_git_process_could_own(tmp_path):
    lock = lock_file(tmp_path / ".git" / "packed-refs.lock", age_s=300)
    older_git = [proc(7, "git.exe", 600), proc(8, "svchost.exe", 9999)]
    assert git_locks.ownerless(lock, NOW, older_git) == "in use"
    remote_helper = [proc(7, "git-remote-https.exe", 600)]
    assert git_locks.ownerless(lock, NOW, remote_helper) == "in use"
    newer_git = [proc(7, "git.exe", 10), proc(8, "svchost.exe", 9999)]
    verdict = git_locks.ownerless(lock, NOW, newer_git)            # all git is newer
    assert verdict is not None and verdict not in janitor._KEEP_REASONS
    no_git = [proc(8, "svchost.exe", 9999)]
    verdict = git_locks.ownerless(lock, NOW, no_git)
    assert verdict is not None and verdict not in janitor._KEEP_REASONS


def test_ownerless_keeps_the_lock_on_an_empty_process_table(tmp_path):
    lock = lock_file(tmp_path / ".git" / "index.lock", age_s=300)
    assert git_locks.ownerless(lock, NOW, []) == "process list unavailable"
    assert "process list unavailable" in janitor._KEEP_REASONS     # same wording


# --- find: the allow-list ---------------------------------------------------------


def test_find_never_returns_agentflow_own_locks(tmp_path):
    common = tmp_path / ".git"
    git_named = [lock_file(common / name) for name in
                 ("index.lock", "packed-refs.lock", "FETCH_HEAD.lock")]
    git_named.append(lock_file(common / "refs" / "remotes" / "origin"
                               / "claude" / "mailbox-relay.lock"))
    git_named.append(lock_file(common / "refs" / "heads" / "main.lock"))
    git_named.append(lock_file(common / "worktrees" / "wt1" / "index.lock"))
    git_named.append(lock_file(common / "worktrees" / "wt1" / "HEAD.lock"))
    ours = [lock_file(common / name) for name in
            ("agentflow-queue.lock", "agentflow-verify-lane.lock",
             "agentflow-entities.lock")]
    (common / "MERGE_HEAD").write_text("x", encoding="utf-8")       # not a .lock
    found = git_locks.find(common)
    assert all(p in found for p in git_named)
    assert common / "agentflow-queue.lock" not in found
    assert common / "agentflow-verify-lane.lock" not in found
    assert common / "agentflow-entities.lock" not in found
    assert common / "MERGE_HEAD" not in found
    assert ours                                                     # fixtures stood up


# --- reap -------------------------------------------------------------------------


def test_reap_removes_the_file_and_returns_its_content(tmp_path):
    settings = SimpleNamespace(state_dir=tmp_path / "sd")
    body = "a" * 40 + "\nrest of the line"
    lock = lock_file(tmp_path / ".git" / "index.lock", content=body)
    size = lock.stat().st_size                      # write_text CRLF-folds on Windows
    head80 = lock.read_bytes()[:80].decode("utf-8")
    info = git_locks.reap(lock, "proof", settings, dry_run=True)
    assert lock.exists()                                            # preview deletes nothing
    assert info["path"] == str(lock) and info["reason"] == "proof"
    assert info["bytes"] == size
    assert info["content"] == head80                                # under 80 bytes: all of it
    info = git_locks.reap(lock, "proof", settings, dry_run=False)
    assert not lock.exists()
    assert info["bytes"] == size and info["content"] == head80
    gone = git_locks.reap(lock, "proof", settings, dry_run=False)
    assert gone["path"] == str(lock)                                # already gone: success


# --- the relay fetch's one retry ----------------------------------------------------


LOCK_ERR = ("error: cannot lock ref 'refs/remotes/origin/claude/mailbox-relay': "
            "Unable to create 'C:/x/.git/refs/remotes/origin/claude/"
            "mailbox-relay.lock': File exists.")


def fake_git(common, fetch_results):
    calls = {"fetch": 0}

    def git(repo, *args, **kw):
        if args[0] == "fetch":
            calls["fetch"] += 1
            return fetch_results.pop(0)
        if args == ("rev-parse", "--git-common-dir"):
            return 0, str(common)
        if args[:3] == ("rev-parse", "--verify", "-q"):
            return 0, "c" * 40
        return 0, ""
    return git, calls


def real_age(path: Path, seconds: float) -> Path:
    """A lock whose mtime is `seconds` before the wall clock _reap_stranded_lock
    consults (it uses datetime.now, not the tests' fixed NOW)."""
    t = datetime.now(timezone.utc).timestamp() - seconds
    os.utime(path, (t, t))
    return path


def test_relay_fetch_retries_once_after_reaping_an_ownerless_lock(tmp_path,
                                                                 monkeypatch):
    common = tmp_path / "common"
    lock = real_age(lock_file(common / "refs" / "remotes" / "origin" / "claude"
                              / "mailbox-relay.lock"), 300)
    procs = [{"pid": 8, "ppid": 0, "name": "git.exe", "cmdline": "",
              "created": datetime.now(timezone.utc).timestamp()}]   # newer than the lock
    monkeypatch.setattr(git_locks, "list_processes", lambda: list(procs))
    git, calls = fake_git(common, [(1, LOCK_ERR), (0, "")])
    branch = mr.Branch(tmp_path / "repo", git=git)
    assert branch.fetch() == "c" * 40
    assert calls["fetch"] == 2 and not lock.exists()

    # a live git process older than the lock could own it: no retry, lock kept
    lock2 = real_age(lock_file(common / "refs" / "remotes" / "origin" / "claude"
                               / "mailbox-relay.lock"), 300)
    procs[0]["created"] = datetime.now(timezone.utc).timestamp() - 600
    git, calls = fake_git(common, [(1, LOCK_ERR)])
    branch = mr.Branch(tmp_path / "repo", git=git)
    with pytest.raises(mr.RelayError, match="owner may be live"):
        branch.fetch()
    assert calls["fetch"] == 1 and lock2.exists()


# --- the janitor kind ------------------------------------------------------------


def settings(tmp_path, janitor_cfg=None, protected=frozenset()):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return SimpleNamespace(state_dir=tmp_path / "sd", workspace=ws,
                           protected=protected, janitor=janitor_cfg or {})


def seams_for(common_map, procs=(), protected=()):
    """seams whose git answers --git-common-dir from common_map {repo: dir}."""
    def git(repo, *args):
        if args == ("rev-parse", "--git-common-dir"):
            return 0, str(common_map[Path(repo).name])
        return 0, ""
    return SimpleNamespace(
        git=git,
        repos=lambda: list(common_map),
        is_protected=lambda r: r in protected,
        list_processes=lambda: list(procs),
    )


def test_janitor_kind_reports_then_reaps_and_obeys_its_gates(tmp_path):
    common = tmp_path / "common"
    procs = [proc(9, "svchost.exe", 9999)]              # readable table, no git

    # dry run (--dry-run): reports the reap it WOULD do, removes nothing
    lock = lock_file(common / "index.lock")
    st = settings(tmp_path)
    sm = seams_for({"Repo": common}, procs=procs)
    out = janitor.janitor_pass(st, NOW, dry_run=True, kinds={"git_locks"}, seams=sm)
    assert len(out["reaped"]) == 1 and "would reap" in out["reaped"][0]
    assert lock.exists()

    # enabled + kind on: the lock is actually unlinked, and janitor.jsonl carries
    # its recorded content instead of a quarantine path
    cfg = {"enabled": True, "dry_run": False, "kinds": {"git_locks": True}}
    out = janitor.janitor_pass(settings(tmp_path, cfg), NOW,
                               kinds={"git_locks"}, seams=sm)
    assert len(out["reaped"]) == 1 and "-> reaped" in out["reaped"][0]
    assert not lock.exists()
    log = tmp_path / "sd" / "janitor.jsonl"
    entry = next(l for l in
                 (json.loads(x) for x in log.read_text(encoding="utf-8").splitlines())
                 if l["kind"] == "git_locks")
    assert entry["content"].startswith("d" * 40) and "trash" not in str(entry)

    # [janitor.kinds] git_locks = false: skipped, never reaped
    lock2 = lock_file(common / "packed-refs.lock")
    cfg_off = {"enabled": True, "dry_run": False, "kinds": {}}
    out = janitor.janitor_pass(settings(tmp_path, cfg_off), NOW,
                               kinds={"git_locks"}, seams=sm)
    assert "git_locks: disabled ([janitor.kinds] git_locks = false)" in out["skipped"]
    assert lock2.exists()

    # an unreadable process table keeps every lock and says why
    out = janitor.janitor_pass(settings(tmp_path, cfg), NOW,
                               kinds={"git_locks"}, seams=seams_for({"Repo": common}))
    assert out["skipped"] == [f"git_locks: {lock2} - process list unavailable"]
    assert lock2.exists()

    # protected repos are never even scanned
    sm_protected = seams_for({"Repo": common}, procs=procs, protected={"Repo"})
    out = janitor.janitor_pass(settings(tmp_path, cfg), NOW,
                               kinds={"git_locks"}, seams=sm_protected)
    assert out["reaped"] == [] and out["skipped"] == [] and lock2.exists()
