"""Main_Reconcile_Step_Directive: the executor around reconcile_classify.

Pure tests only - a scripted FakeGit records every argv and answers by
longest-prefix match, so no repo ever exists on disk. Asserted here: action
order per leg, no --force / +refspec / reset anywhere, dry-run runs no
mutating command at all, a held reconcile.lock is respected, HEAD moving
between actions stops the pass, push_mirror carries the canonical sha (never
local HEAD), conflicts resolve only inside docs/directives/, the [reconcile]
table parses with its defaults, and update.run calls reconcile only under
the flag. test_reconcile_git.py covers the same legs against real git.
"""

import os
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import config, reconcile, reconcile_classify as rc, update

NOW = datetime(2026, 10, 6, 12, 0)
QUEUE = ("docs/directives/A.md",)


class FakeGit:
    """Scripted git(repo, *args) -> (code, out); longest argv prefix wins, a
    callable value answers (repo, *args). Every call lands in .calls."""

    def __init__(self, rules=(), default=(0, "")):
        self.rules = list(rules)
        self.default = default
        self.calls = []

    def __call__(self, repo, *args):
        self.calls.append(args)
        best, value = -1, None
        for prefix, answer in self.rules:
            prefix = tuple(prefix)
            if len(prefix) > best and args[:len(prefix)] == prefix:
                best, value = len(prefix), answer
        if value is None:
            return self.default
        return value(repo, *args) if callable(value) else value

    def ran(self, *args):
        return args in self.calls

    def argv0s(self):
        return [call[0] for call in self.calls]


def commit(sha, *paths, is_merge=False, patch_in_other=False):
    return rc.SideCommit(sha=sha, subject=f"subject of {sha}", paths=tuple(paths),
                         is_merge=is_merge, patch_in_other=patch_in_other)


def remote(name="origin", ahead=0, behind=0, remote_only=(), local_only=(), published=()):
    return rc.RemoteFacts(name=name, ahead=ahead, behind=behind,
                          remote_only=tuple(remote_only), local_only=tuple(local_only),
                          local_only_published_elsewhere=frozenset(published))


def facts(canonical=None, mirrors=(), **kw):
    base = {"branch": "main", "tracked_dirty": False, "in_progress": False,
            "locked": False, "canonical": canonical, "mirrors": tuple(mirrors)}
    base.update(kw)
    return rc.Facts(**base)


def seams(git, logs, notes, pushes, **kw):
    base = dict(
        git=git,
        push=lambda repo, url, refspec, gh_user=None:
            pushes.append((url, refspec, gh_user)) or (True, ""),
        notify=notes.append,
        exists=lambda p: Path(p).exists(),
        log=logs.append,
        sender="test-install",
    )
    base.update(kw)
    return SimpleNamespace(**base)


def execute(plan, git, repo=None, remotes=None, state=None, dry=False, **kw):
    logs, notes, pushes = [], [], []
    out = reconcile.execute(plan, Path(repo or "/r"),
                            seams(git, logs, notes, pushes, **kw),
                            dry, state=state if state is not None else {},
                            remotes=remotes or {})
    return out, git, logs, notes, pushes


def heads(*seq):
    """A rev-parse HEAD answer that walks seq and stays on the last value."""
    seen = []
    def answer(repo, *args):
        seen.append(1)
        return 0, seq[min(len(seen) - 1, len(seq) - 1)]
    return answer


# --- the forbidden surface ----------------------------------------------------


MUTATORS = {"merge", "rebase", "add", "commit", "push", "fetch",
            "reset", "checkout", "stash", "clean"}


def test_dry_run_logs_the_plan_and_runs_nothing():
    canon = remote(behind=1, remote_only=(commit("r1", *QUEUE),))
    mirror = remote(name="forkcopy", ahead=1, local_only=(commit("l1", *QUEUE),))
    plan = rc.plan(facts(canonical=canon, mirrors=(mirror,)))
    git = FakeGit()
    out, git, logs, notes, pushes = execute(plan, git, dry=True)
    assert git.calls == [] and pushes == [] and notes == []
    assert logs == [
        "reconcile: would ff_local origin fast-forward local main to origin/main",
        "reconcile: would push_mirror forkcopy mirror behind local; push canonical sha to it, never a rebase",
    ]
    assert out["acted"] is False and out["dry_run"] is True
    assert [a["status"] for a in out["actions"]] == ["would", "would"]


def test_no_plan_runs_a_forbidden_command():
    canon = remote(behind=1, remote_only=(commit("r1", *QUEUE),))
    scenarios = [
        facts(canonical=canon),
        facts(canonical=remote(ahead=1, local_only=(commit("l1", *QUEUE),))),
        facts(canonical=remote(ahead=1, behind=1,
                               remote_only=(commit("r1", *QUEUE),),
                               local_only=(commit("l1", *QUEUE),))),
        facts(canonical=remote(), mirrors=(
            remote(name="m1", ahead=1, local_only=(commit("l1", *QUEUE),)),
            remote(name="m2", behind=1, remote_only=(commit("r2", *QUEUE),)),
        )),
    ]
    for f in scenarios:
        git = FakeGit({(("rev-parse", "HEAD"), heads("h0")),
                       (("merge", "--no-edit"), (0, "")),
                       (("rev-parse", "origin/main"), (0, "cafe1"))})
        out, git, logs, notes, pushes = execute(rc.plan(f), git,
                                                remotes={"canonical": "origin"})
        argv0 = git.argv0s()
        assert "reset" not in argv0 and "checkout" not in argv0
        assert "stash" not in argv0 and "push" not in argv0
        flat = [arg for call in git.calls for arg in call]
        assert "--force" not in flat and "--force-with-lease" not in flat
        for _url, refspec, _user in pushes:
            assert not refspec.startswith("+") and "--force" not in refspec


# --- the legs -----------------------------------------------------------------


def test_ff_local_merges_ff_only():
    canon = remote(behind=2, remote_only=(commit("r1", *QUEUE),))
    git = FakeGit({(("rev-parse", "HEAD"), (0, "h0"))})
    out, git, logs, notes, pushes = execute(rc.plan(facts(canonical=canon)), git)
    assert git.ran("merge", "--ff-only", "origin/main")
    assert out["acted"] is True and pushes == [] and notes == []
    assert "reconcile: ff_local origin done" in logs


def test_rebase_then_push_canonical_in_order():
    canon = remote(ahead=1, local_only=(commit("l1", *QUEUE),))
    git = FakeGit({(("rev-parse", "HEAD"), (0, "h0")),
                   (("merge-base", "--is-ancestor"), (0, ""))})
    out, git, logs, notes, pushes = execute(rc.plan(facts(canonical=canon)), git)
    mutating = [c for c in git.calls if c[0] in ("rebase", "merge-base")]
    assert mutating == [("rebase", "origin/main"),
                        ("merge-base", "--is-ancestor", "origin/main", "HEAD")]
    assert pushes == [("origin", "HEAD:main", None)]


def test_a_failed_rebase_aborts_and_reports_never_pushes():
    canon = remote(ahead=1, local_only=(commit("l1", *QUEUE),))
    git = FakeGit({(("rev-parse", "HEAD"), (0, "h0")),
                   (("rebase", "origin/main"), (1, "conflict")),
                   (("rev-parse",), (0, "abc123"))})
    out, git, logs, notes, pushes = execute(rc.plan(facts(canonical=canon)), git)
    assert git.ran("rebase", "--abort") and pushes == []
    assert len(notes) == 1 and "rebase onto origin/main failed" in notes[0]
    assert out["actions"][-1]["status"] == "failed"


def test_push_canonical_refuses_when_canonical_is_not_an_ancestor():
    plan = [rc.Action("push_canonical", "origin", "push")]
    git = FakeGit({(("rev-parse", "HEAD"), (0, "h0")),
                   (("merge-base", "--is-ancestor"), (1, "")),
                   (("rev-parse",), (0, "abc123"))})
    out, git, logs, notes, pushes = execute(plan, git)
    assert pushes == [] and len(notes) == 1
    assert "not an ancestor" in notes[0]
    assert out["actions"][-1]["status"] == "failed"


def test_push_mirror_pushes_the_canonical_sha_never_local_head():
    plan = [rc.Action("push_mirror", "forkcopy", "mirror behind")]
    git = FakeGit({(("rev-parse", "HEAD"), (0, "localhead99")),
                   (("rev-parse", "origin/main"), (0, "canonicalsha1"))})
    out, git, logs, notes, pushes = execute(plan, git,
                                            remotes={"canonical": "origin"})
    assert pushes == [("forkcopy", "canonicalsha1:refs/heads/main", None)]
    assert not git.ran("push")           # pushes go through seams.push, not git
    assert all("localhead99" not in p[1] for p in pushes)


def test_mirror_leg_full_order_merge_push_canonical_push_mirror():
    mirror = remote(name="forkcopy", behind=1, remote_only=(commit("m1", *QUEUE),))
    plan = rc.plan(facts(canonical=remote(), mirrors=(mirror,)))
    git = FakeGit({(("rev-parse", "HEAD"), (0, "h0")),
                   (("merge", "--no-edit", "forkcopy/main"), (0, "merged")),
                   (("merge-base", "--is-ancestor"), (0, "")),
                   (("rev-parse", "origin/main"), (0, "mergedsha"))})
    out, git, logs, notes, pushes = execute(plan, git, remotes={"canonical": "origin"})
    assert pushes == [("origin", "HEAD:main", None),
                      ("forkcopy", "mergedsha:refs/heads/main", None)]
    assert out["acted"] is True


# --- HEAD-moved and the lock ----------------------------------------------------


def test_head_moved_between_actions_stops_and_reports():
    canon = remote(ahead=1, local_only=(commit("l1", *QUEUE),))
    plan = rc.plan(facts(canonical=canon))
    # rev-parse HEAD: initial h0, before rebase h0, after rebase h1, before the
    # push h2 - someone else moved it between actions, so the push must not run.
    git = FakeGit({(("rev-parse", "HEAD"), heads("h0", "h0", "h1", "h2")),
                   (("merge-base", "--is-ancestor"), (0, ""))})
    out, git, logs, notes, pushes = execute(plan, git)
    assert pushes == []
    assert out["actions"][-1] == {"kind": "push_canonical", "remote": "origin",
                                  "detail": "push local main to canonical",
                                  "status": "aborted"}
    assert any("moved" in line for line in logs)


def test_execute_takes_the_lock_for_mutations_and_removes_it(tmp_path):
    lock = tmp_path / "reconcile.lock"
    held_seen = []

    def git(repo, *args):
        if args[:1] == ("merge",):
            held_seen.append(lock.exists())
            return 0, ""
        if args == ("rev-parse", "HEAD"):
            return 0, "h0"
        return 0, ""

    plan = [rc.Action("ff_local", "origin", "ff")]
    logs, notes, pushes = [], [], []
    out = reconcile.execute(plan, tmp_path, seams(git, logs, notes, pushes),
                            False, state={},
                            remotes={"canonical": "origin", "state_dir": tmp_path})
    assert held_seen == [True]
    assert not lock.exists()
    assert out["acted"] is True


def test_a_pushes_only_plan_never_touches_the_lock(tmp_path):
    plan = [rc.Action("push_mirror", "forkcopy", "mirror behind")]
    git = FakeGit({(("rev-parse", "HEAD"), (0, "h0")),
                   (("rev-parse", "origin/main"), (0, "c1"))})
    execute(plan, git, remotes={"canonical": "origin", "state_dir": tmp_path})
    assert not (tmp_path / "reconcile.lock").exists()


def test_a_held_lock_is_respected_by_gather_facts(tmp_path):
    (tmp_path / "reconcile.lock").write_text("1\n", encoding="utf-8")
    sm = SimpleNamespace(git=FakeGit(), exists=lambda p: False, log=lambda line: None)
    gathered = reconcile.gather_facts(
        tmp_path, {"canonical": "origin", "state_dir": tmp_path}, sm)
    assert gathered.locked is True
    assert rc.plan(gathered) == [rc.Action("report", None, "reconcile lock held")]


def test_a_stale_lock_is_not_held(tmp_path):
    lock = tmp_path / "reconcile.lock"
    lock.write_text("1\n", encoding="utf-8")
    old = time.time() - (reconcile.LOCK_TTL_S + 60)
    os.utime(lock, (old, old))
    sm = SimpleNamespace(git=FakeGit(), exists=lambda p: False, log=lambda line: None)
    gathered = reconcile.gather_facts(
        tmp_path, {"canonical": "origin", "state_dir": tmp_path}, sm)
    assert gathered.locked is False


# --- the merge leg --------------------------------------------------------------


BODY_C = "# Demo\n\n## Scope\n\nDo the canonical thing.\n"
BODY_O = "# Demo\n\n## Scope\n\nDo the OTHER thing.\n"


def _directive(body, *log_lines):
    from directive_queue_mcp import queue_block as qb
    return body + "\n" + qb.render(qb.QueueState("Queued", "devin",
                                                 log=tuple(log_lines))) + "\n"


def _conflict_git(c_text, o_text, unmerged_path="docs/directives/X.md"):
    stage = ("100644 a1 1\t{p}\n100644 a2 2\t{p}\n100644 a3 3\t{p}"
             .format(p=unmerged_path))
    return FakeGit({
        (("rev-parse", "HEAD"), (0, "h0")),
        (("merge", "--no-edit", "forkcopy/main"), (1, "conflict")),
        (("ls-files", "-u"), (0, stage)),
        (("show", f":1:{unmerged_path}"), (128, "does not exist")),
        (("show", f":2:{unmerged_path}"), (0, c_text)),
        (("show", f":3:{unmerged_path}"), (0, o_text)),
    })


def test_merge_remote_resolves_an_add_add_directive_conflict(tmp_path):
    repo = tmp_path / "repo"
    target = repo / "docs" / "directives" / "X.md"
    target.parent.mkdir(parents=True)
    c_text = _directive(BODY_C, "2026-10-04 10:00 · a · none → Queued",
                        "2026-10-04 10:30 · a · Queued → Approved")
    o_text = _directive(BODY_O, "2026-10-04 10:00 · a · none → Queued",
                        "2026-10-04 10:15 · b · Queued → Blocked")
    git = _conflict_git(c_text, o_text)
    plan = [rc.Action("merge_remote", "forkcopy", "merge")]
    out, git, logs, notes, pushes = execute(
        plan, git, repo=repo, remotes={"canonical": "origin"}, state={})
    # ours (stage 2) is the canonical side on a mirror leg: its body wins, the
    # status log is the union, and the merge commits.
    assert out["actions"][-1]["status"] == "done"
    text = target.read_text(encoding="utf-8")
    assert "canonical thing" in text and "OTHER thing" not in text
    assert "Queued → Approved" in text and "Queued → Blocked" in text
    assert git.ran("add", "--", "docs/directives/X.md")
    assert git.ran("commit", "--no-edit") and not git.ran("merge", "--abort")


def test_a_conflict_outside_directives_aborts_the_merge(tmp_path):
    repo = tmp_path / "repo"
    (repo / "packages").mkdir(parents=True)
    git = _conflict_git("c", "o", unmerged_path="packages/x.py")
    plan = [rc.Action("merge_remote", "forkcopy", "merge")]
    out, git, logs, notes, pushes = execute(
        plan, git, repo=repo, remotes={"canonical": "origin"})
    assert git.ran("merge", "--abort")
    assert not any(c[0] in ("show", "add", "commit") for c in git.calls)
    assert len(notes) == 1 and "outside docs/directives/" in notes[0]


def test_a_none_merge_result_aborts_instead_of_guessing(tmp_path):
    repo = tmp_path / "repo"
    target = repo / "docs" / "directives" / "X.md"
    target.parent.mkdir(parents=True)
    git = _conflict_git("no queue block here", "also not a directive")
    plan = [rc.Action("merge_remote", "forkcopy", "merge")]
    out, git, logs, notes, pushes = execute(
        plan, git, repo=repo, remotes={"canonical": "origin"})
    assert git.ran("merge", "--abort") and not git.ran("commit", "--no-edit")
    assert not target.exists()
    assert len(notes) == 1 and "queue-merge rule" in notes[0]


def test_a_merge_that_fails_with_no_unmerged_paths_reports(tmp_path):
    git = FakeGit({(("rev-parse", "HEAD"), (0, "h0")),
                   (("merge", "--no-edit", "forkcopy/main"), (1, "fatal")),
                   (("ls-files", "-u"), (0, ""))})
    plan = [rc.Action("merge_remote", "forkcopy", "merge")]
    out, git, logs, notes, pushes = execute(
        plan, git, remotes={"canonical": "origin"})
    assert git.ran("merge", "--abort") and len(notes) == 1


# --- report dedup ----------------------------------------------------------------


def test_reports_deliver_once_per_sha_triple():
    plan = [rc.Action("report", "forkcopy", "diverged real")]
    git = FakeGit({(("rev-parse", "HEAD"), (0, "h0")),
                   (("rev-parse",), (0, "sha1"))})
    state, notes, logs, pushes = {}, [], [], []
    sm = seams(git, logs, notes, pushes)
    for _ in range(2):
        reconcile.execute(plan, Path("/r"), sm, False, state=state,
                          remotes={"canonical": "origin"})
    assert len(notes) == 1                    # same triple: reported once
    git2 = FakeGit({(("rev-parse",), (0, "sha2"))})
    reconcile.execute(plan, Path("/r"),
                      seams(git2, logs, notes, pushes), False, state=state,
                      remotes={"canonical": "origin"})
    assert len(notes) == 2                    # a new triple reports again


# --- gather_facts against a scripted seam ---------------------------------------


def test_gather_facts_marks_a_failed_remote_unreachable(tmp_path):
    def fetch(repo, *args):
        return (1, "down") if args == ("fetch", "forkcopy", "--prune") else (0, "")
    rules = [
        (("fetch", "--all", "--prune"), (1, "forkcopy failed")),
        (("fetch",), fetch),
        (("rev-parse", "--abbrev-ref", "HEAD"), (0, "main")),
        (("rev-list", "--left-right", "--count", "main...origin/main"), (0, "0 0")),
        (("rev-parse", "--git-path"), (0, ".git/x")),
        (("status",), (0, "")),
    ]
    git = FakeGit(rules)
    logs = []
    sm = SimpleNamespace(git=git, exists=lambda p: False, log=logs.append)
    gathered = reconcile.gather_facts(
        tmp_path, {"canonical": "origin", "mirrors": ("forkcopy",),
                   "state_dir": tmp_path}, sm)
    assert gathered.canonical is not None and gathered.mirrors == ()
    assert any("forkcopy unreachable" in line for line in logs)


def test_gather_facts_reads_the_side_commit_details(tmp_path):
    log_out = ("c1\x1fQueue: A.md\n\ndocs/directives/A.md\n"
               "c2\x1freal work\n\npackages/x.py\n")
    git = FakeGit({
        (("fetch", "--all", "--prune"), (0, "")),
        (("rev-parse", "--abbrev-ref", "HEAD"), (0, "main")),
        (("rev-list", "--left-right", "--count", "main...origin/main"), (0, "1 1")),
        (("rev-list", "--merges"), (0, "")),
        (("rev-list", "main", "--remotes"), (0, "r1")),
        (("log",), (0, log_out)),
        (("cherry",), (0, "- c2\n+ c1")),
        (("rev-parse", "--git-path"), (0, ".git/x")),
        (("status",), (0, " M x")),
    })
    sm = SimpleNamespace(git=git, exists=lambda p: False, log=lambda line: None)
    gathered = reconcile.gather_facts(
        tmp_path, {"canonical": "origin", "state_dir": tmp_path}, sm)
    canon = gathered.canonical
    assert canon is not None and canon.ahead == 1 and canon.behind == 1
    sides = canon.remote_only + canon.local_only
    by_sha = {c.sha: c for c in sides}
    assert by_sha["c2"].patch_in_other is True
    assert by_sha["c1"].patch_in_other is False
    assert gathered.tracked_dirty is True


# --- the [reconcile] table --------------------------------------------------------


def test_the_reconcile_table_parses_with_its_defaults(tmp_path):
    from tests_loop.test_config import GOOD, write
    s = config.load(write(tmp_path, GOOD))
    assert s.reconcile == {}                       # absent: off, dry-run defaults live in run()
    s = config.load(write(
        tmp_path, GOOD + '\n[reconcile]\nenabled = true\ndry_run = false\n'
                         'canonical = "origin"\nmirrors = ["forkcopy"]\n'))
    assert s.reconcile == {"enabled": True, "dry_run": False,
                           "canonical": "origin", "mirrors": ["forkcopy"]}
    assert s.config_warnings == ()


# --- update.run wiring -----------------------------------------------------------


def _update_settings(tmp_path, enabled):
    sd = tmp_path / "state"
    return SimpleNamespace(state_dir=sd, log_file=sd / "agentflow.log",
                           reconcile={"enabled": enabled},
                           pulse=config.Pulse(tasks=(), auto_update=True))


def _update_seams(git):
    return SimpleNamespace(
        git=git, exists=lambda p: False, uv_sync=lambda repo: (0, ""),
        stop_task=lambda name: True, start_task=lambda name: True,
        task_started=lambda name: NOW, notify=lambda *a, **k: None,
        push=lambda *a, **k: (True, ""), canonical_remote=lambda repo: "origin")


def test_canonical_remote_prefers_the_reconcile_table_then_the_account(monkeypatch):
    """update.py resolves its rebase base and ff target through this one helper -
    the same resolution run() uses - so the two never disagree."""
    monkeypatch.setattr(reconcile, "_canonical_by_account", lambda repo: "upstream")
    pinned = SimpleNamespace(reconcile={"canonical": "rfd"})
    assert reconcile.canonical_remote(pinned, "R") == "rfd"
    assert reconcile.canonical_remote(SimpleNamespace(reconcile={}), "R") == "upstream"
    assert reconcile.canonical_remote(SimpleNamespace(), "R") == "upstream"
    monkeypatch.setattr(reconcile, "_canonical_by_account", lambda repo: None)
    assert reconcile.canonical_remote(SimpleNamespace(), "R") is None


def test_update_run_calls_reconcile_only_when_enabled(tmp_path, monkeypatch):
    from tests_loop.test_update import FakeGit
    calls = []
    monkeypatch.setattr(reconcile, "run", lambda *a: calls.append(a) or {})
    git = FakeGit(after="1111111abc")               # ff no-ops: same head
    update.run(_update_settings(tmp_path, True), {}, NOW, _update_seams(git))
    assert len(calls) == 1
    update.run(_update_settings(tmp_path, False), {}, NOW, _update_seams(FakeGit()))
    assert len(calls) == 1                          # the flag off: no second call


def test_update_run_skips_reconcile_without_the_table(tmp_path, monkeypatch):
    from tests_loop.test_update import FakeGit, s
    calls = []
    monkeypatch.setattr(reconcile, "run", lambda *a: calls.append(a) or {})
    update.run(s(tmp_path, tasks=()), {}, NOW, _update_seams(FakeGit()))
    assert calls == []                              # no [reconcile] attr at all


def test_a_reconcile_failure_never_breaks_update(tmp_path, monkeypatch):
    from tests_loop.test_update import FakeGit
    def boom(*a):
        raise RuntimeError("executor bug")
    monkeypatch.setattr(reconcile, "run", boom)
    out = update.run(_update_settings(tmp_path, True), {}, NOW,
                     _update_seams(FakeGit(after="1111111abc")))
    assert out == {"updated": False}                # update carried on regardless
