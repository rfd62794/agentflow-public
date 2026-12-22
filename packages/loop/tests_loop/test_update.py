import json
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import config, update

NOW = datetime(2026, 9, 21, 12, 0)
BEFORE = "1111111abc"
AFTER = "2222222def"
ORIGIN = "3333333ghi"
TASKS = ("AgentFlow Chat", "AgentFlow Web")


class FakeGit:
    """Scripted `git(repo, *args) -> (code, stdout)`; a successful merge moves HEAD."""

    def __init__(self, branch="main", before=BEFORE, after=AFTER, origin=ORIGIN,
                 merge_code=0, merge_out="", diff="", ahead=0, tags="", tags_code=0,
                 ancestor_code=0):
        self.branch, self.origin, self.merge_code = branch, origin, merge_code
        self.ancestor_code = ancestor_code
        self.merge_out, self.after, self.diff = merge_out, after, diff
        self.ahead, self.tags, self.tags_code = ahead, tags, tags_code
        self.head = before
        self.calls = []

    def __call__(self, repo, *args):
        self.calls.append(args)
        if args == ("rev-parse", "--abbrev-ref", "HEAD"):
            return 0, self.branch
        if args == ("rev-parse", "HEAD"):
            return 0, self.head
        if args[:1] == ("rev-parse",) and len(args) == 2:
            return 0, self.origin              # origin/main or the resolved tag target
        if args[:2] == ("rev-parse", "--git-path"):
            return 0, f".git/{args[2]}"
        if args[:2] == ("rev-list", "--count") and args[2].endswith("/main..HEAD"):
            return 0, str(self.ahead)
        if args[:1] == ("for-each-ref",):
            return self.tags_code, self.tags
        if args[:2] == ("merge-base", "--is-ancestor"):
            return self.ancestor_code, ""
        if args[:2] == ("merge", "--ff-only"):
            if self.merge_code == 0:
                self.head = self.after
            return self.merge_code, self.merge_out
        if args[:2] == ("diff", "--name-only"):
            return 0, self.diff
        raise AssertionError(f"unexpected git call: {args}")

    def ran(self, *args):
        return args in self.calls


def s(tmp_path, tasks=TASKS, remotes=(), auto_update=True):
    sd = tmp_path / "state"
    return SimpleNamespace(state_dir=sd, log_file=sd / "agentflow.log",
                           pulse=config.Pulse(tasks=tasks, auto_update=auto_update,
                                              push_remotes=tuple(
                                                  {"url": r, "gh_user": None}
                                                  if isinstance(r, str) else r
                                                  for r in remotes)))


def seams(git, notes, **kw):
    base = dict(
        git=git,
        exists=lambda path: False,
        uv_sync=lambda repo: (0, "synced"),
        stop_task=lambda name: True,
        start_task=lambda name: True,
        task_started=lambda name: NOW,
        notify=notes.append,
        devin=lambda exe, *a: (0, "You are already on the latest version."),
        ps=lambda command: (0, ""),
        last_runs=lambda: {},
        pid_alive=lambda pid, *a: False,
        canonical_remote=lambda repo: "origin",
    )
    base.update(kw)
    return SimpleNamespace(**base)


def log_lines(st_):
    try:
        return st_.log_file.read_text(encoding="utf-8")
    except OSError:
        return ""


class Order:
    """Records the order stops, starts and the sync happen in."""

    def __init__(self, sync_code=0):
        self.events, self.sync_code = [], sync_code

    def stop(self, name):
        self.events.append(("stop", name))
        return True

    def start(self, name):
        self.events.append(("start", name))
        return True

    def sync(self, repo):
        self.events.append(("sync",))
        return self.sync_code, "sync out"


# --- clean footing --------------------------------------------------------------


def test_skips_when_not_on_main(tmp_path):
    git = FakeGit(branch="directive/whatever")
    out = update.run(s(tmp_path), {}, NOW, seams(git, []))
    assert "skipped" in out and not git.ran("merge", "--ff-only", "origin/main")


def test_skips_when_a_merge_is_in_progress(tmp_path):
    git = FakeGit()
    sm = seams(git, [], exists=lambda p: str(p).endswith("MERGE_HEAD"))
    out = update.run(s(tmp_path), {}, NOW, sm)
    assert "skipped" in out and not git.ran("merge", "--ff-only", "origin/main")


def test_skips_when_a_rebase_is_in_progress(tmp_path):
    git = FakeGit()
    sm = seams(git, [], exists=lambda p: "rebase-merge" in str(p))
    out = update.run(s(tmp_path), {}, NOW, sm)
    assert "skipped" in out and not git.ran("merge", "--ff-only", "origin/main")


# --- the merge --------------------------------------------------------------------


def test_ff_failure_notifies_once_per_origin_sha(tmp_path):
    git = FakeGit(merge_code=1, merge_out="fatal: not possible to fast-forward")
    notes, state = [], {}
    sm = seams(git, notes)
    out = update.run(s(tmp_path), state, NOW, sm)
    assert "error" in out and notes and len(notes) == 1
    update.run(s(tmp_path), state, NOW + timedelta(minutes=2), sm)
    assert len(notes) == 1                            # same origin sha: already reported
    git.origin = "4444444jkl"                         # upstream moved: a NEW failure
    update.run(s(tmp_path), state, NOW + timedelta(minutes=4), sm)
    assert len(notes) == 2


def test_no_change_means_nothing_restarts(tmp_path):
    git = FakeGit(after=BEFORE)                       # merge succeeds, HEAD unmoved
    notes, order = [], Order()
    sm = seams(git, notes, stop_task=order.stop, start_task=order.start,
               uv_sync=order.sync)
    out = update.run(s(tmp_path), {}, NOW, sm)
    assert out == {"updated": False}
    assert order.events == [] and notes == []


# --- restarts ----------------------------------------------------------------------


def test_code_change_stops_then_starts_each_task_without_syncing(tmp_path):
    git = FakeGit(diff="packages/loop/agentflow_loop/levels.py\n")
    notes, order = [], Order()
    sm = seams(git, notes, stop_task=order.stop, start_task=order.start,
               uv_sync=order.sync)
    out = update.run(s(tmp_path), {}, NOW, sm)
    assert order.events == [("stop", "AgentFlow Chat"), ("start", "AgentFlow Chat"),
                            ("stop", "AgentFlow Web"), ("start", "AgentFlow Web")]
    assert out["updated"] and out["restarted"] == list(TASKS) and out["synced"] is False
    assert out["from"] == BEFORE and out["to"] == AFTER
    assert "update: 1111111..2222222, 1 files, sync=False" in log_lines(s_log(tmp_path))


def s_log(tmp_path):
    st_ = SimpleNamespace()
    st_.log_file = tmp_path / "state" / "agentflow.log"
    return st_


def test_lockfile_change_stops_everything_syncs_then_starts_everything(tmp_path):
    git = FakeGit(diff="uv.lock\npackages/loop/agentflow_loop/levels.py\n")
    notes, order = [], Order()
    sm = seams(git, notes, stop_task=order.stop, start_task=order.start,
               uv_sync=order.sync)
    out = update.run(s(tmp_path), {}, NOW, sm)
    assert order.events == [("stop", "AgentFlow Chat"), ("stop", "AgentFlow Web"),
                            ("sync",), ("start", "AgentFlow Chat"), ("start", "AgentFlow Web")]
    assert out["synced"] is True and notes == []
    assert "sync=True" in log_lines(s_log(tmp_path))


def test_a_package_pyproject_also_triggers_the_sync(tmp_path):
    git = FakeGit(diff="packages/chat/pyproject.toml\n")
    order = Order()
    sm = seams(git, [], stop_task=order.stop, start_task=order.start, uv_sync=order.sync)
    out = update.run(s(tmp_path), {}, NOW, sm)
    assert ("sync",) in order.events and out["synced"] is True


def test_tasks_start_even_when_the_sync_fails_and_it_notifies_once(tmp_path):
    git = FakeGit(diff="uv.lock\n")
    notes, order = [], Order(sync_code=1)
    sm = seams(git, notes, stop_task=order.stop, start_task=order.start,
               uv_sync=order.sync)
    out = update.run(s(tmp_path), {}, NOW, sm)
    assert ("start", "AgentFlow Chat") in order.events
    assert ("start", "AgentFlow Web") in order.events
    assert len(notes) == 1 and "uv sync" in notes[0]
    assert out["synced"] is False


def test_a_restart_that_cannot_be_confirmed_is_a_failure(tmp_path):
    git = FakeGit(diff="packages/web/x.py\n")
    notes = []
    sm = seams(git, notes, task_started=lambda name: None)   # never shows a start
    out = update.run(s(tmp_path), {}, NOW, sm)
    assert out["restarted"] == [] and len(notes) == 1


def test_a_stale_last_start_time_is_also_a_failure(tmp_path):
    git = FakeGit(diff="packages/web/x.py\n")
    notes = []
    sm = seams(git, notes, task_started=lambda name: NOW - timedelta(minutes=30))
    out = update.run(s(tmp_path), {}, NOW, sm)
    assert out["restarted"] == [] and len(notes) == 1


def test_a_restarted_task_is_recorded_so_liveness_does_not_start_it_again(tmp_path):
    git = FakeGit(diff="packages/web/x.py\n")
    state = {}
    update.run(s(tmp_path), state, NOW, seams(git, []))
    assert state["tasks"]["AgentFlow Chat"] == NOW.isoformat()


# --- the Mailbox restart is confirmed at /health, not by task_started (3.2) ------

MAILBOX = "AgentFlow Mailbox"


def test_a_hub_reporting_the_new_head_confirms_the_restart(tmp_path):
    """task_started proves pythonw launched; only /health's code_commit proves
    which code it serves. A hub already on the new head confirms in one poll."""
    git = FakeGit(diff="packages/loop/agentflow_loop/mailbox.py\n")
    notes, slept, state = [], [], {}
    seen = []
    sm = seams(git, notes, sleep=slept.append,
               hub_health=lambda url: (seen.append(url), {"code_commit": AFTER})[1])
    out = update.run(s(tmp_path, tasks=(MAILBOX,)), state, NOW, sm)
    assert out["restarted"] == [MAILBOX] and notes == []
    assert slept == [3.0] and seen              # one /health poll, already current
    assert "hub_restart_unconfirmed" not in state.get("update", {})


def test_an_unconfirmed_hub_restart_is_an_alert_recorded_for_doctor(tmp_path):
    """The 2026-09-28 failure mode: the task restarted but the hub never reported
    the new head - that is an alert, not a soft failure, and doctor must keep
    showing it until a confirmed restart clears the flag."""
    git = FakeGit(diff="packages/loop/agentflow_loop/mailbox.py\n")
    seen, state = [], {}
    sm = seams(git, [], sleep=lambda s: None,
               hub_health=lambda url: {"code_commit": BEFORE},
               notify=lambda text, urgent=False, message=None: seen.append(message))
    out = update.run(s(tmp_path, tasks=(MAILBOX,)), state, NOW, sm)
    assert out["restarted"] == [MAILBOX] and len(seen) == 1
    assert seen[0].category == "alert"
    assert "Mailbox task restart unconfirmed: hub still serving" in seen[0].what
    assert BEFORE[:10] in seen[0].what          # the sha it is actually serving
    assert state["update"]["hub_restart_unconfirmed"] == AFTER


def test_the_unconfirmed_alert_sends_once_per_target_sha(tmp_path):
    git = FakeGit(diff="packages/loop/x.py\n")
    seen = []
    sm = seams(git, [], sleep=lambda s: None,
               task_started=lambda name: NOW + timedelta(hours=1),   # both runs confirm
               hub_health=lambda url: {"code_commit": BEFORE},
               notify=lambda text, urgent=False, message=None: seen.append(message))
    # the flag already names this sha: the same restart never re-notifies
    state = {"update": {"hub_restart_unconfirmed": AFTER}}
    update.run(s(tmp_path, tasks=(MAILBOX,)), state, NOW, sm)
    assert seen == [] and state["update"]["hub_restart_unconfirmed"] == AFTER
    # upstream moved again; a NEW unconfirmed restart alerts for the new sha
    git.after = "4444444jkl"
    update.run(s(tmp_path, tasks=(MAILBOX,)), state, NOW + timedelta(minutes=2), sm)
    assert len(seen) == 1 and "4444444jkl"[:10] in seen[0].what
    assert state["update"]["hub_restart_unconfirmed"] == "4444444jkl"


def test_a_confirmed_restart_clears_an_old_unconfirmed_flag(tmp_path):
    git = FakeGit(diff="packages/loop/x.py\n")
    sm = seams(git, [], sleep=lambda s: None,
               hub_health=lambda url: {"code_commit": AFTER})
    state = {"update": {"hub_restart_unconfirmed": BEFORE}}
    update.run(s(tmp_path, tasks=(MAILBOX,)), state, NOW, sm)
    assert "hub_restart_unconfirmed" not in state["update"]


def test_no_mailbox_task_means_no_health_poll(tmp_path):
    git = FakeGit(diff="packages/loop/x.py\n")
    sm = seams(git, [], hub_health=lambda url: 1 / 0)
    out = update.run(s(tmp_path), {}, NOW, sm)   # TASKS has no Mailbox entry
    assert out["restarted"] == list(TASKS)


# --- queue code ---------------------------------------------------------------------


def test_a_queue_change_restarts_the_servers_and_notes_the_mcp_servers(tmp_path):
    # Chat and web import the queue package; only the sessions' MCP servers are left alone.
    git = FakeGit(diff="packages/queue/service.py\n")
    notes, order = [], Order()
    sm = seams(git, notes, stop_task=order.stop, start_task=order.start,
               uv_sync=order.sync)
    out = update.run(s(tmp_path), {}, NOW, sm)
    assert "sync" not in order.events and out["restarted"]
    assert "update: queue code changed - MCP servers restart with their sessions" \
        in log_lines(s_log(tmp_path))


# --- config ---------------------------------------------------------------------------


def test_auto_update_reads_from_the_pulse_table():
    assert config._pulse({"auto_update": True}).auto_update is True
    assert config._pulse({}).auto_update is False


def test_auto_update_accepts_the_main_string_and_rejects_anything_else():
    assert config._pulse({"auto_update": "main"}).auto_update == "main"
    for bad in ("yes", "tags", 2, ["main"]):
        with pytest.raises(config.ConfigError, match="auto_update"):
            config._pulse({"auto_update": bad})


def test_push_remotes_reads_from_the_pulse_table():
    assert config._pulse({"push_remotes": ["x", {"url": "y", "gh_user": "u"}]}).push_remotes == \
        ({"url": "x", "gh_user": None}, {"url": "y", "gh_user": "u"})
    assert config._pulse({}).push_remotes == ()


# --- publishing queue-only local commits (real git, temp repos only) -------------


def live_git(repo, *args):
    r = subprocess.run(["git", "-C", str(repo), "-c", "user.name=test",
                        "-c", "user.email=test@example.com", *args],
                       capture_output=True, text=True)
    return r.returncode, (r.stdout + r.stderr).strip()


def must_git(repo, *args):
    code, out = live_git(repo, *args)
    assert code == 0, f"git {' '.join(str(a) for a in args)}: {out}"
    return out.strip()


def live_seams(notes, **kw):
    return seams(live_git, notes, exists=lambda p: Path(p).exists(), **kw)


def make_repos(tmp_path):
    """repo cloned-able layout: bare `origin` + `mirror`, work `repo`, pusher `other`."""
    origin, mirror = tmp_path / "origin.git", tmp_path / "mirror.git"
    repo, other = tmp_path / "repo", tmp_path / "other"
    must_git(tmp_path, "init", "-q", "-b", "main", "--bare", str(origin))
    must_git(tmp_path, "init", "-q", "-b", "main", "--bare", str(mirror))
    must_git(tmp_path, "init", "-q", "-b", "main", str(repo))
    must_git(repo, "config", "user.name", "test")       # the bounded rebase runs git
    must_git(repo, "config", "user.email", "test@example.com")   # without -c flags
    (repo / "README.md").write_text("demo\n", encoding="utf-8")
    must_git(repo, "add", ".")
    must_git(repo, "commit", "-q", "-m", "init")
    must_git(repo, "remote", "add", "origin", str(origin))
    must_git(repo, "push", "-q", "-u", "origin", "main")
    must_git(tmp_path, "clone", "-q", str(origin), str(other))
    return origin, mirror, repo, other


def local_queue_commit(repo, name="Q.md"):
    path = repo / "docs" / "directives" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"# {name}\n", encoding="utf-8")
    must_git(repo, "add", ".")
    must_git(repo, "commit", "-q", "-m", f"Queue: {name} none -> Queued (robert-claude)")


def test_update_publishes_queue_only_commits_to_origin_and_push_remotes(tmp_path, monkeypatch):
    origin, mirror, repo, other = make_repos(tmp_path)
    # Upstream moved while a queue bookkeeping commit sat unpublished on local main.
    (other / "upstream.txt").write_text("v2\n", encoding="utf-8")
    must_git(other, "add", ".")
    must_git(other, "commit", "-q", "-m", "upstream work")
    must_git(other, "push", "-q", "origin", "main")
    must_git(repo, "fetch", "-q", "origin")
    local_queue_commit(repo)

    monkeypatch.setattr(update, "REPO_ROOT", repo)
    st = s(tmp_path, tasks=(), remotes=(str(mirror),))
    notes = []
    out = update.run(st, {}, NOW, live_seams(notes))

    assert out == {"updated": False}                  # the ff afterwards is a no-op
    assert notes == []
    head = must_git(repo, "rev-parse", "HEAD")
    assert must_git(origin, "rev-parse", "main") == head
    assert must_git(mirror, "rev-parse", "main") == head
    assert "update: published 1 queue commit(s)" in log_lines(s_log(tmp_path))


def test_update_refuses_to_publish_a_merge_as_queue_bookkeeping(tmp_path, monkeypatch):
    origin, _, repo, _ = make_repos(tmp_path)
    must_git(repo, "checkout", "-q", "-b", "queue-branch")
    local_queue_commit(repo, "branch.md")
    must_git(repo, "checkout", "-q", "main")
    local_queue_commit(repo, "main.md")
    must_git(repo, "merge", "-q", "--no-ff", "queue-branch", "-m", "merge queue work")

    monkeypatch.setattr(update, "REPO_ROOT", repo)
    notes, state, pushes = [], {}, []
    sm = live_seams(notes, push=lambda *args: pushes.append(args) or (True, ""))
    st = s(tmp_path, tasks=(), remotes=("https://mirror.example/AgentFlow.git",))
    out = update.run(st, state, NOW, sm)

    assert out == {"skipped": "local commits include a merge - not queue-only"}
    assert notes == [
        "agentflow — auto-update paused\n"
        "local main contains 1 merge commit(s) ahead of origin/main - "
        "not safe to rebase and republish as queue bookkeeping\n"
        "resolve by hand: fetch, confirm main matches origin/main, or push the merge "
        "through its own PR"
    ]
    assert pushes == []
    assert must_git(origin, "rev-parse", "main") != must_git(repo, "rev-parse", "HEAD")
    update.run(st, state, NOW + timedelta(minutes=2), sm)
    assert len(notes) == 1


def test_update_refuses_when_a_local_commit_touches_packages(tmp_path, monkeypatch):
    origin, _, repo, _ = make_repos(tmp_path)
    pkg = repo / "packages" / "thing.py"
    pkg.parent.mkdir(parents=True)
    pkg.write_text("x = 1\n", encoding="utf-8")
    must_git(repo, "add", ".")
    must_git(repo, "commit", "-q", "-m", "real work")

    monkeypatch.setattr(update, "REPO_ROOT", repo)
    notes, state = [], {}
    sm = live_seams(notes)
    out = update.run(s(tmp_path, tasks=()), state, NOW, sm)
    assert out == {"skipped": "local commits beyond queue bookkeeping"}
    assert len(notes) == 1
    update.run(s(tmp_path, tasks=()), state, NOW + timedelta(minutes=2), sm)
    assert len(notes) == 1                            # same HEAD sha: already reported
    # nothing was pushed - a person decides what happens to real work on main
    assert must_git(origin, "rev-parse", "main") != must_git(repo, "rev-parse", "HEAD")


def test_the_coverage_snapshot_paths_are_queue_bookkeeping():
    """The daily coverage refresh commits docs/coverage/latest.{json,md} on main;
    without this the publish guard reads that commit as real work and pauses."""
    assert update._queue_bookkeeping("docs/coverage/latest.json")
    assert update._queue_bookkeeping("docs/coverage/latest.md")
    assert update._queue_bookkeeping("docs/directives/X.md") and update._queue_bookkeeping("STATUS.md")
    assert not update._queue_bookkeeping("docs/ROADMAP.md")
    assert not update._queue_bookkeeping("packages/loop/x.py")


def test_update_aborts_a_conflicting_rebase_and_notifies_once(tmp_path, monkeypatch):
    origin, _, repo, other = make_repos(tmp_path)
    # Both sides create the same directive file differently: the rebase conflicts.
    q_other = other / "docs" / "directives" / "Q.md"
    q_other.parent.mkdir(parents=True)
    q_other.write_text("remote\n", encoding="utf-8")
    must_git(other, "add", ".")
    must_git(other, "commit", "-q", "-m", "remote edit")
    must_git(other, "push", "-q", "origin", "main")
    must_git(repo, "fetch", "-q", "origin")
    q_repo = repo / "docs" / "directives" / "Q.md"
    q_repo.parent.mkdir(parents=True)
    q_repo.write_text("local\n", encoding="utf-8")
    must_git(repo, "add", ".")
    must_git(repo, "commit", "-q", "-m", "Queue: Q.md none -> Queued (robert-claude)")

    monkeypatch.setattr(update, "REPO_ROOT", repo)
    notes, state = [], {}
    sm = live_seams(notes)
    out = update.run(s(tmp_path, tasks=()), state, NOW, sm)
    assert "error" in out
    assert len(notes) == 1 and "rebase" in notes[0]
    update.run(s(tmp_path, tasks=()), state, NOW + timedelta(minutes=2), sm)
    assert len(notes) == 1                            # same HEAD sha: already reported
    # aborted cleanly: no in-progress marker, no leftover working-tree state
    assert not (repo / ".git" / "rebase-merge").exists()
    assert not (repo / ".git" / "rebase-apply").exists()
    assert must_git(repo, "status", "--porcelain") == ""


def test_push_remotes_go_through_pushing_push(tmp_path, monkeypatch):
    """A {url, gh_user} remote is pushed with that gh account's credentials."""
    origin, mirror, repo, _ = make_repos(tmp_path)
    local_queue_commit(repo)
    monkeypatch.setattr(update, "REPO_ROOT", repo)
    calls = []
    sm = live_seams([], push=lambda repo_, url, refspec, gh_user=None:
                    calls.append((url, refspec, gh_user)) or (True, ""))
    st = s(tmp_path, tasks=(),
           remotes=({"url": "https://m.example/AgentFlow.git", "gh_user": "someone"},))
    out = update.run(st, {}, NOW, sm)
    assert out == {"updated": False}
    assert calls == [("https://m.example/AgentFlow.git", "HEAD:main", "someone"),
                     ("https://m.example/AgentFlow.git", "main:main", "someone"),
                     ("https://m.example/AgentFlow.git", "refs/tags/*:refs/tags/*", "someone")]
    assert must_git(origin, "rev-parse", "main") == must_git(repo, "rev-parse", "HEAD")


# --- the update target: release tags vs main ------------------------------------


def test_auto_update_main_fast_forwards_to_origin_main_without_reading_tags(tmp_path):
    git = FakeGit(tags="v9.9.9\n")
    update.run(s(tmp_path, tasks=(), auto_update="main"), {}, NOW, seams(git, []))
    assert git.ran("merge", "--ff-only", "origin/main")
    assert not any(c[0] == "for-each-ref" for c in git.calls)


def test_auto_update_true_fast_forwards_to_the_newest_tag(tmp_path):
    git = FakeGit(tags="v0.2.0\nv0.1.0\n")
    update.run(s(tmp_path, tasks=()), {}, NOW, seams(git, []))
    assert git.ran("for-each-ref", "refs/tags", "--sort=-creatordate",
                   "--format=%(refname:short)")
    assert git.ran("merge", "--ff-only", "v0.2.0")
    assert not git.ran("merge", "--ff-only", "origin/main")


def test_auto_update_true_falls_back_to_origin_main_when_there_are_no_tags(tmp_path):
    git = FakeGit(tags="")
    update.run(s(tmp_path, tasks=()), {}, NOW, seams(git, []))
    assert git.ran("merge", "--ff-only", "origin/main")


def test_auto_update_true_falls_back_when_the_tag_listing_fails(tmp_path):
    git = FakeGit(tags_code=128)
    update.run(s(tmp_path, tasks=()), {}, NOW, seams(git, []))
    assert git.ran("merge", "--ff-only", "origin/main")


# --- the canonical remote (2026-12-03: never a literal origin) -------------------


def test_canonical_upstream_is_the_ff_target_never_origin(tmp_path):
    git = FakeGit(tags="")
    sm = seams(git, [], canonical_remote=lambda repo: "upstream")
    update.run(s(tmp_path, tasks=(), auto_update="main"), {}, NOW, sm)
    assert git.ran("merge", "--ff-only", "upstream/main")
    assert not any("origin/main" in " ".join(c) for c in git.calls)


def test_update_resolves_canonical_through_the_reconcile_helper(tmp_path, monkeypatch):
    """No seam: the [reconcile] canonical / by-account helper reconcile and merge
    use decides - the same call, so the two can never disagree."""
    from agentflow_loop import reconcile
    monkeypatch.setattr(reconcile, "_canonical_by_account", lambda repo: "upstream")
    git = FakeGit()
    sm = seams(git, [])
    del sm.canonical_remote
    update.run(s(tmp_path, tasks=(), auto_update="main"), {}, NOW, sm)
    assert git.ran("merge", "--ff-only", "upstream/main")


def test_no_canonical_remote_refuses_to_rebase_or_ff_and_notifies_once(tmp_path):
    git = FakeGit(ahead=2)
    notes, state = [], {}
    sm = seams(git, notes, canonical_remote=lambda repo: None)
    out = update.run(s(tmp_path), state, NOW, sm)
    assert out["skipped"].startswith("no canonical remote")
    assert not any(c[:1] in {("merge",), ("rebase",)} for c in git.calls)
    update.run(s(tmp_path), state, NOW + timedelta(minutes=2), sm)
    assert len(notes) == 1 and "no canonical remote" in notes[0]


def test_a_canonical_head_that_does_not_descend_is_refused_once(tmp_path):
    """The last-known canonical head is the floor: a canonical main that does
    not descend from it (a rewrite, a wrong remote) is never a base."""
    git = FakeGit(ancestor_code=1)
    notes = []
    state = {"update": {"canonical_head": "0000000old"}}
    sm = seams(git, notes)
    out = update.run(s(tmp_path), state, NOW, sm)
    assert "not a descendant" in out["skipped"]
    assert not any(c[:1] in {("merge",), ("rebase",)} for c in git.calls)
    update.run(s(tmp_path), state, NOW + timedelta(minutes=2), sm)
    assert len(notes) == 1 and "diverged" in notes[0]
    assert state["update"]["canonical_head"] == "0000000old"     # never moved backwards


def test_a_descending_canonical_head_advances_the_record(tmp_path):
    git = FakeGit(after=BEFORE)
    state = {"update": {"canonical_head": "0000000old"}}
    update.run(s(tmp_path), state, NOW, seams(git, []))
    assert git.ran("merge-base", "--is-ancestor", "0000000old", ORIGIN)
    assert state["update"]["canonical_head"] == ORIGIN


def make_diverged(tmp_path):
    """The Tower shape: canonical `upstream` + a diverged `origin` mirror with a
    commit canonical lacks; `other` pushes new work to upstream."""
    upstream, origin = tmp_path / "upstream.git", tmp_path / "origin.git"
    repo, other = tmp_path / "repo", tmp_path / "other"
    must_git(tmp_path, "init", "-q", "-b", "main", "--bare", str(upstream))
    must_git(tmp_path, "init", "-q", "-b", "main", "--bare", str(origin))
    must_git(tmp_path, "init", "-q", "-b", "main", str(repo))
    must_git(repo, "config", "user.name", "test")
    must_git(repo, "config", "user.email", "test@example.com")
    (repo / "README.md").write_text("demo\n", encoding="utf-8")
    must_git(repo, "add", ".")
    must_git(repo, "commit", "-q", "-m", "init")
    must_git(repo, "remote", "add", "upstream", str(upstream))
    must_git(repo, "remote", "add", "origin", str(origin))
    must_git(repo, "push", "-q", "upstream", "main")
    must_git(repo, "push", "-q", "origin", "main")
    # the mirror diverges: a commit only origin carries
    must_git(tmp_path, "clone", "-q", str(origin), str(tmp_path / "mirrorwork"))
    mw = tmp_path / "mirrorwork"
    (mw / "mirror_only.txt").write_text("org-only\n", encoding="utf-8")
    must_git(mw, "add", ".")
    must_git(mw, "commit", "-q", "-m", "mirror-only work")
    must_git(mw, "push", "-q", "origin", "main")
    # canonical moves on too
    must_git(tmp_path, "clone", "-q", str(upstream), str(other))
    (other / "upstream.txt").write_text("v2\n", encoding="utf-8")
    must_git(other, "add", ".")
    must_git(other, "commit", "-q", "-m", "canonical work")
    must_git(other, "push", "-q", "origin", "main")
    must_git(repo, "fetch", "-q", "upstream")
    must_git(repo, "fetch", "-q", "origin")
    return upstream, origin, repo


def test_canonical_upstream_rebases_onto_upstream_main_never_the_mirror(tmp_path, monkeypatch):
    upstream, origin, repo = make_diverged(tmp_path)
    local_queue_commit(repo)
    mirror_tip = must_git(origin, "rev-parse", "main")
    monkeypatch.setattr(update, "REPO_ROOT", repo)
    notes = []
    sm = live_seams(notes, canonical_remote=lambda r: "upstream")
    out = update.run(s(tmp_path, tasks=(), auto_update="main"), {}, NOW, sm)
    assert out == {"updated": False} and notes == []
    head = must_git(repo, "rev-parse", "HEAD")
    assert must_git(upstream, "rev-parse", "main") == head        # published to canonical
    assert (repo / "upstream.txt").exists()                       # rebased onto canonical
    assert not (repo / "mirror_only.txt").exists()                # mirror never entered main
    assert live_git(repo, "merge-base", "--is-ancestor", mirror_tip, "HEAD")[0] != 0
    assert must_git(origin, "rev-parse", "main") == mirror_tip     # mirror untouched


def test_a_diverged_origin_is_never_the_ff_target(tmp_path, monkeypatch):
    """HEAD sits at the shared root, so a ff to the mirror's main WOULD apply -
    and would drag mirror-only work into main. Canonical decides the target."""
    upstream, origin, repo = make_diverged(tmp_path)
    monkeypatch.setattr(update, "REPO_ROOT", repo)
    sm = live_seams([], canonical_remote=lambda r: "upstream")
    update.run(s(tmp_path, tasks=(), auto_update="main"), {}, NOW, sm)
    assert must_git(repo, "rev-parse", "HEAD") == must_git(upstream, "rev-parse", "main")
    assert not (repo / "mirror_only.txt").exists()


def test_a_mirror_only_tag_is_refused_as_the_ff_target(tmp_path, monkeypatch):
    upstream, origin, repo = make_diverged(tmp_path)
    must_git(repo, "tag", "v9.9.9", "origin/main")       # the newest tag lives on the mirror
    before = must_git(repo, "rev-parse", "HEAD")
    monkeypatch.setattr(update, "REPO_ROOT", repo)
    notes = []
    sm = live_seams(notes, canonical_remote=lambda r: "upstream")
    out = update.run(s(tmp_path, tasks=()), {}, NOW, sm)
    assert out == {"skipped": "v9.9.9 is not contained in upstream/main"}
    assert must_git(repo, "rev-parse", "HEAD") == before
    assert len(notes) == 1 and "non-canonical" in notes[0]


def diverged_with_queue_commit(tmp_path):
    """make_repos + an upstream commit fetched + one local queue commit: the
    publish has a real rebase to do."""
    origin, _, repo, other = make_repos(tmp_path)
    (other / "upstream.txt").write_text("v2\n", encoding="utf-8")
    must_git(other, "add", ".")
    must_git(other, "commit", "-q", "-m", "upstream work")
    must_git(other, "push", "-q", "origin", "main")
    must_git(repo, "fetch", "-q", "origin")
    local_queue_commit(repo)
    return origin, repo


def started_rebase_state(gitdir, head, *, orig=None, name="refs/heads/main"):
    """What git leaves behind for a rebase of `head` on main (rebase-merge/)."""
    d = gitdir / "rebase-merge"
    d.mkdir()
    (d / "orig-head").write_text((orig or head) + "\n", encoding="utf-8")
    (d / "head-name").write_text(name + "\n", encoding="utf-8")
    return d


def conflicting_queue_commit(tmp_path):
    """make_repos + a local queue commit that CONFLICTS with a fetched upstream
    one: a real `git rebase` stops mid-way, detached, with rebase-merge/ on disk."""
    origin, _, repo, other = make_repos(tmp_path)
    q_other = other / "docs" / "directives" / "Q.md"
    q_other.parent.mkdir(parents=True)
    q_other.write_text("remote\n", encoding="utf-8")
    must_git(other, "add", ".")
    must_git(other, "commit", "-q", "-m", "remote edit")
    must_git(other, "push", "-q", "origin", "main")
    must_git(repo, "fetch", "-q", "origin")
    q_repo = repo / "docs" / "directives" / "Q.md"
    q_repo.parent.mkdir(parents=True)
    q_repo.write_text("local\n", encoding="utf-8")
    must_git(repo, "add", ".")
    must_git(repo, "commit", "-q", "-m", "Queue: Q.md none -> Queued (robert-claude)")
    return origin, repo


def killed_midway(gitdir, *, before_abort=None, abort_calls=None):
    """A git_bounded seam over REAL git for the timeout shape: the rebase really
    runs and stops mid-way (real rebase-merge/, detached HEAD), then reads as a
    timeout whose killed git left its index.lock and HEAD.lock behind. The abort
    is real git too - so it only works if the locks are gone first."""
    def run(repo_, *args, timeout):
        if args[0] == "rebase" and args[1] != "--abort":
            update.git_bounded(repo_, *args, timeout=timeout)         # real, leaves state
            (gitdir / "index.lock").write_text("", encoding="utf-8")
            (gitdir / "HEAD.lock").write_text("", encoding="utf-8")
            return update.TIMED_OUT, "timed out after 90s - process tree killed"
        if abort_calls is not None:
            abort_calls.append(args)
        if before_abort is not None:
            before_abort()
        return update.git_bounded(repo_, *args, timeout=timeout)
    return run


def test_a_rebase_timeout_clears_the_killed_locks_first_so_the_real_abort_restores_main(
        tmp_path, monkeypatch):
    origin, repo = conflicting_queue_commit(tmp_path)
    before = must_git(repo, "rev-parse", "HEAD")
    gitdir = repo / ".git"
    theirs = gitdir / "ORIG_HEAD.lock"       # there before the rebase began: not ours
    theirs.write_text("", encoding="utf-8")
    aborts = []
    monkeypatch.setattr(update, "REPO_ROOT", repo)
    notes = []
    sm = live_seams(notes, git_alive=lambda r: False,
                    git_bounded=killed_midway(gitdir, abort_calls=aborts))
    out = update.run(s(tmp_path, tasks=()), {}, NOW, sm)
    assert "error" in out and "timed out" in out["error"]
    assert len(aborts) == 1                                   # the abort really ran...
    assert must_git(repo, "symbolic-ref", "HEAD") == "refs/heads/main"   # ...and worked
    assert must_git(repo, "rev-parse", "HEAD") == before
    assert not (gitdir / "rebase-merge").exists() and not (gitdir / "rebase-apply").exists()
    assert not (gitdir / "index.lock").exists() and not (gitdir / "HEAD.lock").exists()
    assert theirs.exists()                   # never ours to remove
    assert must_git(repo, "status", "--porcelain") == ""
    assert len(notes) == 1 and "abort failed" not in notes[0]
    assert "cleared HEAD.lock, index.lock" in log_lines(s_log(tmp_path))


def test_a_failed_abort_after_a_timeout_is_reported_truthfully_and_never_as_aborted(
        tmp_path, monkeypatch):
    """A live writer takes index.lock between our clear and our abort: the real
    abort exits 128, the checkout stays mid-rebase, and the alert says so."""
    origin, repo = conflicting_queue_commit(tmp_path)
    gitdir = repo / ".git"
    monkeypatch.setattr(update, "REPO_ROOT", repo)
    notes = []
    sm = live_seams(notes, git_alive=lambda r: False,
                    git_bounded=killed_midway(
                        gitdir, before_abort=lambda: (gitdir / "index.lock").write_text(
                            "", encoding="utf-8")))
    out = update.run(s(tmp_path, tasks=()), {}, NOW, sm)
    assert "error" in out and "abort failed" in out["error"]
    assert (gitdir / "rebase-merge").exists()                 # really left mid-rebase
    assert len(notes) == 1
    assert "abort failed" in notes[0] and "left mid-rebase" in notes[0]
    assert "manual recovery" in notes[0] and "rebase --abort" in notes[0]
    assert "- aborted" not in notes[0] and "aborted" not in notes[0].replace("abort failed", "")


def test_no_abort_is_attempted_over_a_lock_another_git_process_may_hold(tmp_path, monkeypatch):
    origin, repo = conflicting_queue_commit(tmp_path)
    gitdir = repo / ".git"
    aborts = []
    monkeypatch.setattr(update, "REPO_ROOT", repo)
    notes = []
    sm = live_seams(notes, git_alive=lambda r: True,
                    git_bounded=killed_midway(gitdir, abort_calls=aborts))
    out = update.run(s(tmp_path, tasks=()), {}, NOW, sm)
    assert aborts == []                                       # would fail or race the writer
    assert (gitdir / "index.lock").exists() and (gitdir / "rebase-merge").exists()
    assert "error" in out and "left mid-rebase" in out["error"]
    assert len(notes) == 1 and "manual recovery" in notes[0]


def test_a_timeout_clears_no_lock_while_another_git_process_is_alive(tmp_path, monkeypatch):
    origin, repo = diverged_with_queue_commit(tmp_path)
    gitdir = repo / ".git"

    def hung(repo_, *args, timeout):
        if args[0] == "rebase" and args[1] != "--abort":
            (gitdir / "index.lock").write_text("", encoding="utf-8")
            return update.TIMED_OUT, "timed out after 90s - process tree killed"
        return 0, ""

    monkeypatch.setattr(update, "REPO_ROOT", repo)
    sm = live_seams([], git_bounded=hung, git_alive=lambda r: True)   # a live writer
    out = update.run(s(tmp_path, tasks=()), {}, NOW, sm)
    assert "error" in out
    assert (gitdir / "index.lock").exists()       # could be that writer's: untouched
    assert "cleared" not in log_lines(s_log(tmp_path))


def test_an_unreadable_process_scan_reads_as_a_live_git(tmp_path):
    seams_ = SimpleNamespace(ps=lambda cmd: (1, ""))
    assert update_canonical_alive(tmp_path, seams_) is True
    seams_ = SimpleNamespace(ps=lambda cmd: (_ for _ in ()).throw(OSError("no powershell")))
    assert update_canonical_alive(tmp_path, seams_) is True


def update_canonical_alive(repo, seams_):
    from agentflow_loop import update_canonical
    import sys
    saved = sys.modules.get("psutil")
    sys.modules["psutil"] = None             # force the `ps` seam path
    try:
        return update_canonical._git_alive_in(repo, seams_)
    finally:
        if saved is None:
            sys.modules.pop("psutil", None)
        else:
            sys.modules["psutil"] = saved


def test_an_ordinary_rebase_failure_never_deletes_another_actors_lock(tmp_path, monkeypatch):
    """git has already released its own locks when a rebase simply fails (a
    conflict): any lock present then belongs to someone else - e.g. a queue
    commit running under its own lock in this same checkout."""
    origin, _, repo, other = make_repos(tmp_path)
    q_other = other / "docs" / "directives" / "Q.md"
    q_other.parent.mkdir(parents=True)
    q_other.write_text("remote\n", encoding="utf-8")
    must_git(other, "add", ".")
    must_git(other, "commit", "-q", "-m", "remote edit")
    must_git(other, "push", "-q", "origin", "main")
    must_git(repo, "fetch", "-q", "origin")
    q_repo = repo / "docs" / "directives" / "Q.md"
    q_repo.parent.mkdir(parents=True)
    q_repo.write_text("local\n", encoding="utf-8")
    must_git(repo, "add", ".")
    must_git(repo, "commit", "-q", "-m", "Queue: Q.md none -> Queued (robert-claude)")
    foreign = repo / ".git" / "packed-refs.lock"

    def with_foreign_lock(repo_, *args, timeout):
        if args[0] == "rebase" and args[1] != "--abort":
            foreign.write_text("", encoding="utf-8")     # another writer's, mid-flight
        return update.git_bounded(repo_, *args, timeout=timeout)

    monkeypatch.setattr(update, "REPO_ROOT", repo)
    notes = []
    out = update.run(s(tmp_path, tasks=()), {}, NOW,
                     live_seams(notes, git_bounded=with_foreign_lock,
                                git_alive=lambda r: False))
    assert "error" in out and "timed out" not in out["error"]
    assert foreign.exists()                              # an ordinary failure: untouched
    assert not (repo / ".git" / "rebase-merge").exists()     # our own rebase was aborted
    assert not (repo / ".git" / "rebase-apply").exists()


def test_a_rebase_already_in_progress_is_not_ours_and_is_left_alone(tmp_path):
    origin, repo = diverged_with_queue_commit(tmp_path)
    head = must_git(repo, "rev-parse", "HEAD")
    state = started_rebase_state(repo / ".git", head, orig="f" * 40)   # someone else's
    calls = []
    sm = live_seams([], git_bounded=lambda r, *a, timeout: calls.append(a) or (0, ""))
    from agentflow_loop import update_canonical
    code, out = update_canonical._bounded_rebase(repo, s(tmp_path), sm, "a" * 40)
    assert code == update.FOREIGN_REBASE and "rebase-merge" in out
    assert calls == [] and state.exists()                # no rebase, no abort


def test_a_rebase_another_actor_starts_mid_call_is_never_aborted(tmp_path):
    """The window between update's in-progress check and its rebase: the other
    actor's rebase-merge appears, ours fails with 'already in progress', and the
    unconditional abort of old would have aborted THEIRS."""
    origin, repo = diverged_with_queue_commit(tmp_path)
    head = must_git(repo, "rev-parse", "HEAD")
    calls = []

    def racing(repo_, *args, timeout):
        calls.append(args[:2])
        if args[0] == "rebase" and args[1] != "--abort":
            started_rebase_state(repo / ".git", head, orig="e" * 40)
            return 128, "fatal: It seems that there is already a rebase-merge directory"
        raise AssertionError("abort must not run")

    from agentflow_loop import update_canonical
    code, out = update_canonical._bounded_rebase(
        repo, s(tmp_path), live_seams([], git_bounded=racing), "a" * 40)
    assert code == 128 and [c[0] for c in calls] == ["rebase"]
    assert (repo / ".git" / "rebase-merge").exists()     # theirs, untouched


def test_the_publish_waits_on_the_queue_lock_and_holds_it_while_it_works(tmp_path, monkeypatch):
    from directive_queue_mcp import store
    origin, repo = diverged_with_queue_commit(tmp_path)
    monkeypatch.setattr(update, "REPO_ROOT", repo)
    held = []

    def probe(repo_, *args, timeout):
        # while update rebases, a second writer cannot take the queue lock
        other = store.QueueLock(repo_, timeout=0.2)
        held.append(not other.try_acquire())
        return update.git_bounded(repo_, *args, timeout=timeout)

    out = update.run(s(tmp_path, tasks=()), {}, NOW, live_seams([], git_bounded=probe))
    assert out == {"updated": False} and held == [True]
    assert store.QueueLock(repo, timeout=1).try_acquire()     # released afterwards


def test_a_busy_queue_lock_defers_the_publish_to_the_next_pass(tmp_path, monkeypatch):
    import sys
    from directive_queue_mcp import store
    origin, repo = diverged_with_queue_commit(tmp_path)
    monkeypatch.setattr(update, "REPO_ROOT", repo)
    before = must_git(repo, "rev-parse", "HEAD")
    calls = []
    # another live process (a queue write in flight) holds the lock
    holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    lock = store.QueueLock(repo, timeout=1)
    try:
        lock._path.parent.mkdir(parents=True, exist_ok=True)
        lock._path.write_text(str(holder.pid), encoding="ascii")
        sm = live_seams([], git_bounded=lambda *a, **k: calls.append(a) or (0, ""),
                        queue_lock=lambda r: store.QueueLock(r, timeout=0.3))
        out = update.run(s(tmp_path, tasks=()), {}, NOW, sm)
        assert lock._path.read_text(encoding="ascii").strip() == str(holder.pid)   # untouched
    finally:
        holder.kill()
        holder.wait()
        lock._path.unlink(missing_ok=True)
    assert "queue lock busy" in out["skipped"] and calls == []
    assert must_git(repo, "rev-parse", "HEAD") == before      # nothing rebased
    assert must_git(origin, "rev-parse", "main") != before    # nothing pushed


# --- doctor + the one-file reset after a canonical history rewrite ----------------


def test_a_canonical_rewrite_pauses_until_the_reset_flag_is_dropped(tmp_path):
    git = FakeGit(ancestor_code=1)
    notes = []
    state = {"update": {"canonical_head": "0000000old"}}
    sm = seams(git, notes)
    st = s(tmp_path)
    assert "not a descendant" in update.run(st, state, NOW, sm)["skipped"]
    assert state["update"]["diverged_at"] == ORIGIN
    flag = st.state_dir / "update-reset-canonical"
    flag.parent.mkdir(parents=True, exist_ok=True)
    flag.write_text("", encoding="utf-8")
    out = update.run(st, state, NOW + timedelta(minutes=2), sm)
    assert out.get("updated") is True
    assert not flag.exists()                                  # consumed once
    assert state["update"]["canonical_head"] == ORIGIN       # re-seeded
    assert "diverged_at" not in state["update"]               # the doctor row clears


def test_git_bounded_kills_a_hung_tree_in_time(tmp_path):
    origin, _, repo, _ = make_repos(tmp_path)
    import time
    started = time.monotonic()
    code, out = update.git_bounded(repo, "-c", "alias.slow=!sleep 30", "slow", timeout=1)
    assert code == update.TIMED_OUT and "timed out" in out
    assert time.monotonic() - started < 20


# --- mirroring main and tags to push_remotes -------------------------------------


def test_a_successful_update_mirrors_main_and_tags_to_every_push_remote(tmp_path):
    git = FakeGit(after=BEFORE)                    # a no-op tick still mirrors
    calls = []

    def fake_push(repo, url, refspec, gh_user=None):
        calls.append((url, refspec, gh_user))
        return (False, "denied") if "bad" in url else (True, "")

    sm = seams(git, [], push=fake_push)
    st = s(tmp_path, tasks=(), remotes=("https://a/x.git",
                                       {"url": "https://bad/y.git", "gh_user": "u"}))
    out = update.run(st, {}, NOW, sm)
    assert out == {"updated": False}
    # the failing remote neither raises nor blocks the other, order preserved
    assert calls == [("https://a/x.git", "main:main", None),
                     ("https://a/x.git", "refs/tags/*:refs/tags/*", None),
                     ("https://bad/y.git", "main:main", "u"),
                     ("https://bad/y.git", "refs/tags/*:refs/tags/*", "u")]
    log = log_lines(s_log(tmp_path))
    assert "update: mirror push main to https://a/x.git: ok" in log
    assert "update: mirror push tags to https://a/x.git: ok" in log
    assert "update: mirror push main to https://bad/y.git: denied" in log
    assert "update: mirror push tags to https://bad/y.git: denied" in log


def test_a_failed_merge_never_mirrors(tmp_path):
    git = FakeGit(merge_code=1, merge_out="fatal: not possible to fast-forward")
    calls = []
    sm = seams(git, [], push=lambda *a: calls.append(a) or (True, ""))
    out = update.run(s(tmp_path, tasks=(), remotes=("https://a/x.git",)), {}, NOW, sm)
    assert "error" in out and calls == []


def test_update_push_failure_notifies_once_and_still_fast_forwards(tmp_path, monkeypatch):
    origin, _, repo, _ = make_repos(tmp_path)
    local_queue_commit(repo)

    monkeypatch.setattr(update, "REPO_ROOT", repo)
    missing = str(tmp_path / "missing.git")           # push_remotes target that cannot work
    notes, state = [], {}
    sm = live_seams(notes)
    out = update.run(s(tmp_path, tasks=(), remotes=(missing,)), state, NOW, sm)
    assert out == {"updated": False}                  # origin push worked; ff is a no-op
    assert len(notes) == 1 and "push failed" in notes[0]
    assert must_git(origin, "rev-parse", "main") == must_git(repo, "rev-parse", "HEAD")


def capture_announce(monkeypatch):
    from directive_queue_mcp import relay
    sent = []
    monkeypatch.setattr(relay, "announce",
                        lambda kind, payload, **kw: sent.append((kind, payload)) or {})
    return sent


def test_update_announces_main_advanced_per_remote_that_took_the_push(tmp_path, monkeypatch):
    """Every remote that moved gets a main_advanced announce - the stale-mirror
    fix: a peer judging main off its own copy reads the sha from /head instead."""
    origin, mirror, repo, _ = make_repos(tmp_path)
    local_queue_commit(repo)
    monkeypatch.setattr(update, "REPO_ROOT", repo)
    sent = capture_announce(monkeypatch)
    out = update.run(s(tmp_path, tasks=(), remotes=(str(mirror),)), {}, NOW,
                     live_seams([]))
    assert out == {"updated": False}
    head = must_git(repo, "rev-parse", "HEAD")
    assert sent == [("main_advanced", {"repo": "repo", "remote": "origin",
                                       "sha": head, "suite": None}),
                    ("main_advanced", {"repo": "repo", "remote": str(mirror),
                                       "sha": head, "suite": None})]


def test_a_remote_whose_push_failed_gets_no_announce(tmp_path, monkeypatch):
    origin, _, repo, _ = make_repos(tmp_path)
    local_queue_commit(repo)
    monkeypatch.setattr(update, "REPO_ROOT", repo)
    sent = capture_announce(monkeypatch)
    missing = str(tmp_path / "missing.git")
    update.run(s(tmp_path, tasks=(), remotes=(missing,)), {}, NOW, live_seams([]))
    assert [p["remote"] for _, p in sent] == ["origin"]


def test_nothing_to_publish_announces_nothing(tmp_path, monkeypatch):
    origin, _, repo, _ = make_repos(tmp_path)
    monkeypatch.setattr(update, "REPO_ROOT", repo)
    sent = capture_announce(monkeypatch)
    update.run(s(tmp_path, tasks=()), {}, NOW, live_seams([]))
    assert sent == []


def test_an_announce_failure_never_breaks_update(tmp_path, monkeypatch):
    from directive_queue_mcp import relay
    origin, _, repo, _ = make_repos(tmp_path)
    local_queue_commit(repo)
    monkeypatch.setattr(update, "REPO_ROOT", repo)
    monkeypatch.setattr(relay, "announce",
                        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("down")))
    out = update.run(s(tmp_path, tasks=()), {}, NOW, live_seams([]))
    assert out == {"updated": False}
    assert must_git(origin, "rev-parse", "main") == must_git(repo, "rev-parse", "HEAD")


# --- the devin_cli step ---------------------------------------------------------


# What `devin update` actually printed on 2026-09-21 (v3000.10.31): ANSI spinner,
# then the fixed installer line, exit 0.
DEVIN_UPDATE_AVAILABLE = \
    "\x1b[?2004h Checking for updates... \x1b[0m" \
    "\x1b[?2004l\xe2\x97\x86 To update, run: irm https://cli.devin.ai/install.ps1 | iex"
DEVIN_CURRENT = "You are already on the latest version."


class FakeDevin:
    """Scripted `devin(exe, *args) -> (code, out)`; --version walks `versions` and
    stays on the last one, so before/after differ only when the fake is told so."""

    def __init__(self, update_out=DEVIN_CURRENT, update_code=0,
                 versions=("devin 3000.10.31 (b98cc431)", "devin 3000.11.1 (aa11bb22)")):
        self.update_out, self.update_code = update_out, update_code
        self.versions, self.vi = list(versions), 0
        self.calls = []

    def __call__(self, exe, *args):
        self.calls.append((exe, *args))
        if args == ("update",):
            return self.update_code, self.update_out
        if args == ("--version",):
            out = self.versions[min(self.vi, len(self.versions) - 1)]
            self.vi += 1
            return 0, out
        raise AssertionError(f"unexpected devin call: {args}")


def test_devin_cli_installs_when_the_check_finds_an_update(tmp_path):
    devin = FakeDevin(update_out=DEVIN_UPDATE_AVAILABLE)
    notes, ps_calls = [], []
    st_ = s(tmp_path)
    st_.devin_cli = "C:/bin/devin.exe"
    sm = seams(FakeGit(), notes, devin=devin,
               ps=lambda command: ps_calls.append(command) or (0, "ok"))
    out = update.devin_cli(st_, {}, NOW, sm)
    assert out == {"updated": True, "from": "3000.10.31", "to": "3000.11.1"}
    # the check ran the real exe, then the fixed install line - never --force
    assert devin.calls[0] == ("C:/bin/devin.exe", "update")
    # the process scan runs first (no devin* process -> the install proceeds)
    assert ps_calls == [update._DEVIN_PROC_SCAN, update.DEVIN_INSTALL_COMMAND]
    assert notes == ["agentflow — devin cli 3000.10.31 -> 3000.11.1\nno action needed"]


def test_devin_cli_skips_when_the_cli_is_current(tmp_path):
    devin = FakeDevin(update_out=DEVIN_CURRENT)
    ps_calls = []
    sm = seams(FakeGit(), [], devin=devin,
               ps=lambda command: ps_calls.append(command) or (0, ""))
    out = update.devin_cli(s(tmp_path), {}, NOW, sm)
    assert out == {"skipped": "current"} and ps_calls == []


def test_devin_cli_never_installs_while_a_devin_run_is_live(tmp_path):
    devin = FakeDevin(update_out=DEVIN_UPDATE_AVAILABLE)
    notes, ps_calls = [], []
    runs = {("agentflow", "x.md"): {"agent": "devin-tower", "pid": 4242, "proc_started": 1.0}}
    sm = seams(FakeGit(), notes, devin=devin,
               ps=lambda command: ps_calls.append(command) or (0, ""),
               last_runs=lambda: runs, pid_alive=lambda pid, *a: pid == 4242)
    out = update.devin_cli(s(tmp_path), {}, NOW, sm)
    assert out == {"skipped": "devin run in flight"}
    assert ps_calls == [] and notes == []


def test_devin_cli_a_live_claude_run_does_not_block_the_install(tmp_path):
    devin = FakeDevin(update_out=DEVIN_UPDATE_AVAILABLE)
    runs = {("repo", "x.md"): {"agent": "claude", "pid": 7}}
    ps_calls = []
    sm = seams(FakeGit(), [], devin=devin,
               ps=lambda command: ps_calls.append(command) or (0, ""),
               last_runs=lambda: runs, pid_alive=lambda pid, *a: True)
    out = update.devin_cli(s(tmp_path), {}, NOW, sm)
    assert out["updated"] is True
    assert ps_calls == [update._DEVIN_PROC_SCAN, update.DEVIN_INSTALL_COMMAND]


def test_devin_cli_never_installs_while_an_interactive_devin_process_is_live(tmp_path):
    """A devin.exe with no runs.jsonl record (a terminal or ACP session) still
    locks the exe - the process scan is what sees it (the ~70/day storm)."""
    devin = FakeDevin(update_out=DEVIN_UPDATE_AVAILABLE)
    notes, ps_calls = [], []
    procs = json.dumps({"ProcessId": 5150, "Name": "devin.exe"})

    def ps(command):
        ps_calls.append(command)
        return (0, procs) if command == update._DEVIN_PROC_SCAN else (0, "ok")

    sm = seams(FakeGit(), notes, devin=devin, ps=ps)   # last_runs: {} - no record
    out = update.devin_cli(s(tmp_path), {}, NOW, sm)
    assert out == {"skipped": "devin run in flight"}
    assert ps_calls == [update._DEVIN_PROC_SCAN]       # the install line never ran
    assert notes == []


def test_devin_cli_installs_when_the_process_scan_finds_no_devin(tmp_path):
    """Only unrelated processes running -> the 'devin%' CIM filter returns
    nothing, and the install proceeds."""
    devin = FakeDevin(update_out=DEVIN_UPDATE_AVAILABLE)
    ps_calls = []

    def ps(command):
        ps_calls.append(command)
        return (0, "") if command == update._DEVIN_PROC_SCAN else (0, "ok")

    sm = seams(FakeGit(), [], devin=devin, ps=ps)
    out = update.devin_cli(s(tmp_path), {}, NOW, sm)
    assert out["updated"] is True
    assert ps_calls == [update._DEVIN_PROC_SCAN, update.DEVIN_INSTALL_COMMAND]


def test_devin_cli_an_unreadable_process_list_reads_as_no_devin(tmp_path):
    devin = FakeDevin(update_out=DEVIN_UPDATE_AVAILABLE)

    def ps(command):
        if command == update._DEVIN_PROC_SCAN:
            raise OSError("no powershell")
        return (0, "ok")

    sm = seams(FakeGit(), [], devin=devin, ps=ps)
    out = update.devin_cli(s(tmp_path), {}, NOW, sm)
    assert out["updated"] is True


def test_devin_cli_a_failed_install_backs_off_for_the_check_window(tmp_path):
    """The failure writes its own timestamp: a second call inside
    DEVIN_CHECK_EVERY skips before `devin update` is even asked again."""
    versions = ("devin 3000.10.31 (b98cc431)",)      # the install moves nothing
    devin = FakeDevin(update_out=DEVIN_UPDATE_AVAILABLE, versions=versions)
    sm = seams(FakeGit(), [], devin=devin, ps=lambda command: (1, "access denied"))
    st_, state = s(tmp_path), {}
    assert "error" in update.devin_cli(st_, state, NOW, sm)
    assert state["update"]["devin_install_failed_at"] == NOW.isoformat()
    calls = len(devin.calls)
    out = update.devin_cli(st_, state, NOW + timedelta(minutes=1), sm)
    assert out["skipped"].startswith("install failed")
    assert len(devin.calls) == calls                 # not even `devin update` re-ran


def test_devin_cli_install_failure_is_recorded_and_notified_once(tmp_path):
    versions = ("devin 3000.10.31 (b98cc431)",)      # the install moved nothing
    devin = FakeDevin(update_out=DEVIN_UPDATE_AVAILABLE, versions=versions)
    notes, state = [], {}
    sm = seams(FakeGit(), notes, devin=devin, ps=lambda command: (1, "access denied"))
    st_ = s(tmp_path)
    out = update.devin_cli(st_, state, NOW, sm)
    assert "error" in out and out["from"] == "3000.10.31"
    assert len(notes) == 1 and "install failed" in notes[0]
    later = NOW + update.DEVIN_CHECK_EVERY + timedelta(minutes=1)
    update.devin_cli(st_, state, later, sm)         # same target: already reported
    assert len(notes) == 1


def test_devin_cli_rechecks_at_most_once_per_gap(tmp_path):
    devin = FakeDevin(update_out=DEVIN_CURRENT)
    sm = seams(FakeGit(), [], devin=devin)
    st_, state = s(tmp_path), {}
    assert update.devin_cli(st_, state, NOW, sm) == {"skipped": "current"}
    out = update.devin_cli(st_, state, NOW + timedelta(minutes=1), sm)
    assert out["skipped"].startswith("checked")
    assert devin.calls == [( "devin", "update")]    # no second network check


def test_devin_cli_a_failed_check_is_an_error_result(tmp_path):
    devin = FakeDevin(update_code=1, update_out="network unreachable")
    notes = []
    sm = seams(FakeGit(), notes, devin=devin)
    out = update.devin_cli(s(tmp_path), {}, NOW, sm)
    assert "error" in out and notes == []


def test_devin_cli_a_no_op_install_that_matches_the_installer_cache_is_current(tmp_path):
    """2026-09-28 cleanroom: `devin update` printed "To update, run: ..." while the
    installer's own cached_version.json said the installed 3000.11.3 was latest -
    a false positive that raised an install-failed alert every 6 hours. When the
    install moves nothing and the installer's cache names the installed version,
    the CLI is current: no failure timestamp, no alert."""
    cli = tmp_path / "cli"
    (cli / "bin").mkdir(parents=True)
    (cli / "cached_version.json").write_text('{"latest": "3000.11.3"}', encoding="utf-8")
    versions = ("devin 3000.11.3 (9c803229faa4)",)      # the install moved nothing
    devin = FakeDevin(update_out=DEVIN_UPDATE_AVAILABLE, versions=versions)
    notes, state = [], {}
    sm = seams(FakeGit(), notes, devin=devin, ps=lambda command: (0, "ok"))
    st_ = s(tmp_path)
    st_.devin_cli = str(cli / "bin" / "devin.exe")
    out = update.devin_cli(st_, state, NOW, sm)
    assert out == {"skipped": "current (installer latest)", "version": "3000.11.3"}
    assert notes == [] and "devin_install_failed_at" not in state["update"]


def test_devin_cli_a_no_op_install_with_no_installer_cache_is_still_a_failure(tmp_path):
    """No cached_version.json beside the exe: the old verdict stands, so a genuinely
    broken install is still reported."""
    versions = ("devin 3000.10.31 (b98cc431)",)
    devin = FakeDevin(update_out=DEVIN_UPDATE_AVAILABLE, versions=versions)
    notes, state = [], {}
    sm = seams(FakeGit(), notes, devin=devin, ps=lambda command: (0, "ok"))
    st_ = s(tmp_path)
    st_.devin_cli = str(tmp_path / "nowhere" / "bin" / "devin.exe")
    out = update.devin_cli(st_, state, NOW, sm)
    assert "error" in out and "version still 3000.10.31" in out["error"]
    assert len(notes) == 1 and "install failed" in notes[0]


# --- WP5: `uv sync` survives a locked .venv exe ---------------------------------


def test_uv_sync_retries_a_locked_exe_until_it_frees(tmp_path):
    """A live `uv run` child holds .venv shims open on Windows; `uv sync` then
    fails with 'used by another process'. The lock is transient - the runner
    waits and retries instead of reporting a failure that resolves itself."""
    from agentflow_loop import uv_sync as uv_mod
    calls = []

    def run(repo):
        calls.append(repo)
        return (1, "error: failed to remove file: The process cannot access "
                   "the file because it is being used by another process. "
                   "(os error 32)") if len(calls) < 3 else (0, "synced")

    sleeps = []
    code, out = uv_mod.sync(tmp_path, run=run, sleep=sleeps.append)
    assert code == 0 and out == "synced"
    assert len(calls) == 3
    assert sleeps == [uv_mod.LOCK_DELAY_S] * 2


def test_uv_sync_a_non_lock_failure_returns_immediately(tmp_path):
    from agentflow_loop import uv_sync as uv_mod
    calls = []

    def run(repo):
        calls.append(repo)
        return 1, "error: No solution found when resolving dependencies"

    code, out = uv_mod.sync(tmp_path, run=run, sleep=lambda s: calls.append("slept"))
    assert code == 1 and "No solution" in out and len(calls) == 1


def test_uv_sync_a_persistent_lock_gives_up_after_the_cap(tmp_path):
    from agentflow_loop import uv_sync as uv_mod
    calls = []
    code, out = uv_mod.sync(
        tmp_path,
        run=lambda repo: (calls.append(repo) or (1, "Access is denied. (os error 5)")),
        sleep=lambda s: None)
    assert code == 1 and "Access is denied" in out
    assert len(calls) == uv_mod.LOCK_RETRIES


def test_update_uv_sync_still_matches_the_port_signature(tmp_path):
    """levels builds its seams over update.uv_sync and the port contract pins
    uv_sync(repo) - the WP5 retry sits one call deep inside it."""
    import inspect
    assert list(inspect.signature(update.uv_sync).parameters) == ["repo"]
