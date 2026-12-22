"""handoff: a machine going dark hands its AgentFlow work to the peer install.

autosave pushes in-progress directive branches to the publish remotes; `agentflow
handoff` commits a dying run's WIP, pushes and Blocks it for the peer; takeover on
the receiving install recreates the branch from the remote and requeues the
directive. No real network, gh, processes or remotes: git/push/pid/peers/queue
writes all go through seams, except one store-level legality check on real text.
"""

import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import collective, config, handoff, levels

NOW = datetime(2026, 9, 22, 12, 0)


def s(tmp_path, **kw):
    sd = tmp_path / "state"
    base = dict(name="tower-b", workspace=tmp_path / "ws", state_dir=sd,
                log_file=sd / "agentflow.log", lock_file=sd / "tick.lock",
                protected=frozenset(), pulse=config.Pulse(), board_file=None,
                limits=SimpleNamespace(max_concurrent_agents=1), budget={},
                collective={"enabled": True, "label": "Tower",
                            "publish_remotes": [{"url": "R1", "gh_user": None}, "R2"],
                            "peers": [{"install": "personal-laptop"}],
                            "takeover": True},
                notifier="x")
    base.update(kw)
    return SimpleNamespace(**base)


class Notes:
    def __init__(self):
        self.lines = []

    def notify(self, text, *, urgent=False):
        self.lines.append(text)
        return "sent"


def directive(repo, name, label, branch=None, base_branch=None):
    return SimpleNamespace(repo=repo, path=Path(name), queue_label=label,
                           branch=branch, base_branch=base_branch)


class FakeGit:
    """(code, out) git fake covering every call handoff makes."""

    def __init__(self, sha="abc1234def", porcelain="", remote_sha="",
                 merge_base=0, branch_exists=False, remote_branch_exists=True,
                 show_text=""):
        self.sha = sha
        self.porcelain = porcelain
        self.remote_sha = remote_sha
        self.merge_base = merge_base
        self.branch_exists = branch_exists
        self.remote_branch_exists = remote_branch_exists
        self.show_text = show_text
        self.calls = []

    def __call__(self, repo, *args, input_text=None):
        self.calls.append((str(repo), args))
        a = args[0] if args else ""
        if a == "status":
            return 0, self.porcelain
        if a in ("add", "commit", "fetch", "branch"):
            return 0, ""
        if a == "rev-parse":
            if "--verify" in args:
                ref = args[-1]
                if ref.startswith("refs/remotes/"):
                    return (0, "ff00ff") if self.remote_branch_exists else (128, "")
                return (0, "aa00aa") if self.branch_exists else (128, "")
            return 0, self.sha
        if a == "symbolic-ref":
            return 0, "origin/main"
        if a == "ls-remote":
            return (0, f"{self.remote_sha}\trefs/heads/x") if self.remote_sha else (0, "")
        if a == "merge-base":
            return self.merge_base, ""
        if a == "show":
            return (0, self.show_text) if self.show_text else (1, "")
        raise AssertionError(f"unexpected git call: {args}")


def seams(**kw):
    base = dict(
        git=FakeGit(),
        scan=lambda ws: [],
        last_runs=lambda: {},
        pid_alive=lambda pid, *a: False,
        stop_pid=lambda pid: False,
        push=lambda repo, url, refspec, gh_user=None: (True, ""),
        set_status=lambda *a, **k: {"status": "ok"},
        worktrees_root=lambda: Path("nowhere"),
        peers_cached=lambda st, now: [],
        notifier=lambda st: Notes(),
        task_state=lambda name: "Running",
        budget_lines=lambda st: [],
    )
    base.update(kw)
    return SimpleNamespace(**base)


def block_text(status, log=()):
    lines = ["<!-- queue:start -->", "## Queue", "", "| Field | Value |", "|---|---|",
             f"| Status | {status} |", "| Assigned to | devin |",
             "| Branch | directive/agentflow-x-directive |", "| Base branch | main |",
             "", "**Status log**"]
    lines += [f"- {e}" for e in log]
    lines.append("<!-- queue:end -->")
    return "\n".join(lines)


def peer_doc(updated_at, agentflow_queue=None, run_files=()):
    return {"install": "personal-laptop", "label": "Laptop",
            "updated_at": updated_at.isoformat(),
            "runs": {"agentflow": [{"file": f, "since": "t"} for f in run_files],
                     "other_count": 0},
            "queue": {"agentflow": dict(agentflow_queue or {}), "other": {}}}


def peer_entry(doc, install="personal-laptop"):
    return {"install": install, "doc": doc, "error": "",
            "fetched_at": NOW.isoformat()}


# --- autosave ------------------------------------------------------------------


def test_autosave_pushes_only_branches_with_new_commits(tmp_path):
    st = s(tmp_path)
    branch = "directive/agentflow-x-directive"
    dirs = [directive("AgentFlow", "X_Directive.md", "In progress", branch)]
    runs = {("agentflow", "x_directive.md"): {"pid": 10}}
    pushes = []
    # R1 already has the tip; R2's tip is an ancestor (behind) -> only R2 is pushed
    seen = {}

    def git(repo, *args, input_text=None):
        if args[0] == "ls-remote":
            url = args[1]
            seen["ls"] = seen.get("ls", 0) + 1
            return 0, f"{'abc1234def' if url == 'R1' else '9999000'}\trefs/heads/{branch}"
        if args[0] == "rev-parse":
            return 0, "abc1234def"
        if args[0] == "merge-base":
            return 0, ""
        raise AssertionError(args)

    sm = seams(git=git, scan=lambda ws: dirs, last_runs=lambda: runs,
               push=lambda repo, url, refspec, gh_user=None: pushes.append((url, refspec)) or (True, ""))
    out = handoff.autosave(st, NOW, sm)
    assert pushes == [("R2", f"refs/heads/{branch}:refs/heads/{branch}")]
    assert out["pushed"] == [f"X_Directive.md -> R2"]
    assert out["current"] == ["X_Directive.md -> R1"]


def test_autosave_pushes_a_branch_the_remote_does_not_have(tmp_path):
    st = s(tmp_path)
    branch = "directive/agentflow-x-directive"
    dirs = [directive("AgentFlow", "X_Directive.md", "In progress", branch)]
    runs = {("agentflow", "x_directive.md"): {"pid": 10}}
    pushes = []
    git = FakeGit()                                       # ls-remote -> ""
    sm = seams(git=git, scan=lambda ws: dirs, last_runs=lambda: runs,
               push=lambda repo, url, refspec, gh_user=None: pushes.append(url) or (True, ""))
    out = handoff.autosave(st, NOW, sm)
    assert pushes == ["R1", "R2"] and len(out["pushed"]) == 2


def test_autosave_never_moves_other_repos_or_other_installs_runs(tmp_path):
    st = s(tmp_path)
    dirs = [
        directive("OtherRepo", "Secret.md", "In progress", "directive/otherrepo-secret"),
        directive("AgentFlow", "Not_Mine.md", "In progress", "directive/agentflow-not-mine"),
        directive("AgentFlow", "Approved_One.md", "Approved", "directive/agentflow-approved"),
        directive("AgentFlow", "No_Branch.md", "In progress", None),
    ]
    runs = {("otherrepo", "secret.md"): {"pid": 1},
            ("agentflow", "approved_one.md"): {"pid": 2},
            ("agentflow", "no_branch.md"): {"pid": 3}}
    calls = []
    sm = seams(git=FakeGit(), scan=lambda ws: dirs, last_runs=lambda: runs,
               push=lambda *a, **k: calls.append(a) or (True, ""))
    out = handoff.autosave(st, NOW, sm)
    assert calls == []                                    # no push for any of them
    assert out["skipped"] == ["No_Branch.md: no branch recorded"]


def test_autosave_is_a_noop_without_publish_remotes(tmp_path):
    st = s(tmp_path, collective={"publish_remotes": []})
    out = handoff.autosave(st, NOW, seams(scan=lambda ws: pytest.fail("should not scan")))
    assert out == {"pushed": [], "current": [], "failed": [], "skipped": []}


def test_autosave_skips_a_diverged_remote_rather_than_forcing(tmp_path):
    st = s(tmp_path)
    branch = "directive/agentflow-x-directive"
    dirs = [directive("AgentFlow", "X_Directive.md", "In progress", branch)]
    runs = {("agentflow", "x_directive.md"): {"pid": 10}}
    pushes = []
    git = FakeGit(remote_sha="deadbeef", merge_base=1)    # remote tip not an ancestor
    sm = seams(git=git, scan=lambda ws: dirs, last_runs=lambda: runs,
               push=lambda *a, **k: pushes.append(a) or (True, ""))
    out = handoff.autosave(st, NOW, sm)
    assert pushes == [] and out["skipped"]


# --- handoff -------------------------------------------------------------------


def handoff_setup(tmp_path, porcelain="", **git_kw):
    """A live AgentFlow In-progress directive with a worktree, plus its seams."""
    st = s(tmp_path)
    wt_root = tmp_path / ".worktrees"
    wt = wt_root / "AgentFlow--agentflow-x-directive"
    wt.mkdir(parents=True, exist_ok=True)
    branch = "directive/agentflow-x-directive"
    dirs = [directive("AgentFlow", "X_Directive.md", "In progress", branch)]
    runs = {("agentflow", "x_directive.md"): {"pid": 4242, "started": "t", "proc_started": 1.0}}
    git = FakeGit(porcelain=porcelain, **git_kw)
    return st, wt_root, dirs, runs, git


def test_handoff_commits_wip_only_when_the_worktree_is_dirty(tmp_path, monkeypatch):
    monkeypatch.setattr(collective, "publish_if_changed",
                        lambda *a, **k: {"published": True})
    st, wt_root, dirs, runs, git = handoff_setup(tmp_path, porcelain=" M foo.py\n")
    sm = seams(git=git, scan=lambda ws: dirs, last_runs=lambda: runs,
               worktrees_root=lambda: wt_root)
    out = handoff.handoff(st, NOW, seams=sm)
    wt_calls = [a for repo, a in git.calls if "AgentFlow--" in repo]
    assert ("status", "--porcelain") in wt_calls
    assert ("add", "-A") in wt_calls
    assert ("commit", "-m", "WIP (handoff 2026-09-22): not verified") in wt_calls
    assert out["handed"][0]["wip"] is True

    st, wt_root, dirs, runs, git = handoff_setup(tmp_path, porcelain="")
    sm = seams(git=git, scan=lambda ws: dirs, last_runs=lambda: runs,
               worktrees_root=lambda: wt_root)
    out = handoff.handoff(st, NOW, seams=sm)
    wt_calls = [a for repo, a in git.calls if "AgentFlow--" in repo]
    assert wt_calls == [("status", "--porcelain")]       # clean: no add/commit
    assert out["handed"][0]["wip"] is False


def test_handoff_pushes_blocks_with_the_note_and_publishes(tmp_path, monkeypatch):
    published = []
    monkeypatch.setattr(collective, "publish_if_changed",
                        lambda st_, now, sm: published.append(now) or {"published": True})
    st, wt_root, dirs, runs, git = handoff_setup(tmp_path)
    writes, pushes = [], []
    sm = seams(git=git, scan=lambda ws: dirs, last_runs=lambda: runs,
               worktrees_root=lambda: wt_root,
               push=lambda repo, url, refspec, gh_user=None: pushes.append(url) or (True, ""),
               set_status=lambda *a, **k: writes.append((a, k)) or {"status": "Blocked"})
    out = handoff.handoff(st, NOW, seams=sm)
    assert pushes == ["R1", "R2"]
    repo, file, new, expected = writes[0][0]
    assert (repo, file, new, expected) == ("AgentFlow", "X_Directive.md", "Blocked", "In progress")
    note = writes[0][1]["note"]
    assert note == ("handoff: continue on personal-laptop from "
                    "directive/agentflow-x-directive (abc1234def)")
    assert out["handed"][0]["blocked"] and published == [NOW]
    assert out["lines"] and "X_Directive.md" in out["lines"][0]


def test_handoff_stops_the_run_only_with_stop_and_a_live_pid(tmp_path, monkeypatch):
    monkeypatch.setattr(collective, "publish_if_changed", lambda *a, **k: {"published": True})
    st, wt_root, dirs, runs, git = handoff_setup(tmp_path)
    stopped = []
    sm = seams(git=git, scan=lambda ws: dirs, last_runs=lambda: runs,
               worktrees_root=lambda: wt_root, pid_alive=lambda pid, *a: True,
               stop_pid=lambda pid: stopped.append(pid) or True)
    out = handoff.handoff(st, NOW, seams=sm)              # no --stop
    assert stopped == [] and out["handed"][0]["stopped"] is False
    out = handoff.handoff(st, NOW, stop=True, seams=sm)   # --stop, alive
    assert stopped == [4242] and out["handed"][0]["stopped"] is True

    sm = seams(git=git, scan=lambda ws: dirs, last_runs=lambda: runs,
               worktrees_root=lambda: wt_root, pid_alive=lambda pid, *a: False,
               stop_pid=lambda pid: pytest.fail("stop_pid on a dead run"))
    handoff.handoff(st, NOW, stop=True, seams=sm)         # --stop, already dead


def test_handoff_leaves_in_progress_when_a_push_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(collective, "publish_if_changed", lambda *a, **k: {"published": True})
    st, wt_root, dirs, runs, git = handoff_setup(tmp_path)
    writes = []
    sm = seams(git=git, scan=lambda ws: dirs, last_runs=lambda: runs,
               worktrees_root=lambda: wt_root,
               push=lambda repo, url, refspec, gh_user=None: (url != "R2", "boom"),
               set_status=lambda *a, **k: writes.append(a) or {"status": "Blocked"})
    out = handoff.handoff(st, NOW, seams=sm)
    assert writes == []                                   # never blocked: work stayed put
    assert out["handed"] == [] and out["errors"]


def test_handoff_reports_nothing_to_do(tmp_path, monkeypatch):
    monkeypatch.setattr(collective, "publish_if_changed", lambda *a, **k: {"published": True})
    st = s(tmp_path)
    out = handoff.handoff(st, NOW, seams=seams())
    assert out["handed"] == [] and out["lines"] == ["nothing to hand off"]


# --- takeover --------------------------------------------------------------------


def takeover_setup(tmp_path, local_label="In progress", remote_text=""):
    """A stale peer doc naming X_Directive.md, the local directive, fake git."""
    st = s(tmp_path)
    dirs = [directive("AgentFlow", "X_Directive.md", local_label,
                      "directive/agentflow-x-directive")]
    git = FakeGit(show_text=remote_text)
    return st, dirs, git


def test_takeover_ignores_a_fresh_peer(tmp_path):
    st, dirs, git = takeover_setup(tmp_path)
    doc = peer_doc(NOW - timedelta(minutes=5),
                   {"In progress": ["X_Directive.md"]}, run_files=["X_Directive.md"])
    sm = seams(git=git, scan=lambda ws: dirs,
               peers_cached=lambda st_, now: [peer_entry(doc)],
               set_status=lambda *a, **k: pytest.fail("no writes for a fresh peer"))
    out = handoff.takeover(st, NOW, sm)
    assert out["taken"] == [] and git.calls == []         # not even a fetch


def test_takeover_picks_up_a_stale_peers_in_progress_work(tmp_path):
    st, dirs, git = takeover_setup(tmp_path)
    doc = peer_doc(NOW - timedelta(minutes=60), {"In progress": ["X_Directive.md"]},
                   run_files=["X_Directive.md"])          # alive by the stale doc
    writes = []
    sm = seams(git=git, scan=lambda ws: dirs,
               peers_cached=lambda st_, now: [peer_entry(doc)],
               set_status=lambda *a, **k: writes.append((a, k)) or {"status": a[2]})
    out = handoff.takeover(st, NOW, sm)
    assert out["taken"] and "X_Directive.md" in out["taken"][0]
    args = [a for _, a in git.calls]
    assert ("fetch", "origin") in args
    # the local branch is created from the remote so the dispatcher can reuse it
    assert ("branch", "directive/agentflow-x-directive",
            "origin/directive/agentflow-x-directive") in args
    # In progress -> Blocked (takeover note), then the tick's auto-retry edge
    assert [a[2] for a, _ in writes] == ["Blocked", "Queued", "Approved"]
    assert writes[1][1]["note"].startswith("auto-retry 1/1:")
    assert writes[1][1]["actor"] == handoff.TAKEOVER_ACTOR


def test_takeover_reuses_an_existing_local_branch(tmp_path):
    st, dirs, git = takeover_setup(tmp_path)
    git.branch_exists = True
    doc = peer_doc(NOW - timedelta(minutes=60), {"In progress": ["X_Directive.md"]})
    sm = seams(git=git, scan=lambda ws: dirs,
               peers_cached=lambda st_, now: [peer_entry(doc)])
    out = handoff.takeover(st, NOW, sm)
    assert out["taken"]
    assert not any(a[0] == "branch" for _, a in git.calls)   # no re-creation


def test_takeover_takes_a_handed_off_directive_on_a_fresh_doc(tmp_path):
    text = block_text("Blocked", [
        "2026-09-22 11:55 · agentflow-handoff · In progress → Blocked — "
        "handoff: continue on tower-b from directive/agentflow-x-directive (abc1234)"])
    st, dirs, git = takeover_setup(tmp_path, local_label="Blocked", remote_text=text)
    doc = peer_doc(NOW - timedelta(minutes=3), {"Blocked": ["X_Directive.md"]})
    writes = []
    sm = seams(git=git, scan=lambda ws: dirs,
               peers_cached=lambda st_, now: [peer_entry(doc)],
               set_status=lambda *a, **k: writes.append(a[2]) or {"status": a[2]})
    out = handoff.takeover(st, NOW, sm)
    assert out["taken"] and writes == ["Queued", "Approved"]


def test_takeover_never_takes_a_run_the_fresh_doc_shows_alive(tmp_path):
    text = block_text("Blocked", [
        "2026-09-22 11:55 · agentflow-handoff · In progress → Blocked — handoff: continue on x"])
    st, dirs, git = takeover_setup(tmp_path, local_label="Blocked", remote_text=text)
    doc = peer_doc(NOW - timedelta(minutes=3), {"Blocked": ["X_Directive.md"]},
                   run_files=["X_Directive.md"])          # fresh doc, still alive
    sm = seams(git=git, scan=lambda ws: dirs,
               peers_cached=lambda st_, now: [peer_entry(doc)],
               set_status=lambda *a, **k: pytest.fail("live run must not be taken"))
    out = handoff.takeover(st, NOW, sm)
    assert out["taken"] == [] and "alive" in out["skipped"][0]


def test_takeover_leaves_a_blocked_directive_without_the_handoff_note(tmp_path):
    text = block_text("Blocked", [
        "2026-09-22 11:55 · dispatcher · In progress → Blocked — dispatch died at spawn: boom"])
    st, dirs, git = takeover_setup(tmp_path, local_label="Blocked", remote_text=text)
    doc = peer_doc(NOW - timedelta(minutes=60), {"Blocked": ["X_Directive.md"]})
    sm = seams(git=git, scan=lambda ws: dirs,
               peers_cached=lambda st_, now: [peer_entry(doc)],
               set_status=lambda *a, **k: pytest.fail("no handoff note, no takeover"))
    out = handoff.takeover(st, NOW, sm)
    assert out["taken"] == []


def test_takeover_never_touches_another_repo(tmp_path):
    st = s(tmp_path)
    # the peer doc's agentflow list names a file this install does not have locally
    doc = peer_doc(NOW - timedelta(minutes=60),
                   {"In progress": ["Ghost_Directive.md"]},
                   run_files=[])
    doc["queue"]["other"] = {"In progress": 4}           # counts only - never even named
    sm = seams(git=FakeGit(), scan=lambda ws: [],         # nothing local
               peers_cached=lambda st_, now: [peer_entry(doc)],
               set_status=lambda *a, **k: pytest.fail("no local directive, no writes"))
    out = handoff.takeover(st, NOW, sm)
    assert out["taken"] == [] and "not a local AgentFlow directive" in out["skipped"][0]


def test_takeover_never_grabs_a_directive_this_install_is_running(tmp_path):
    st, dirs, git = takeover_setup(tmp_path)
    doc = peer_doc(NOW - timedelta(minutes=60), {"In progress": ["X_Directive.md"]})
    runs = {("agentflow", "x_directive.md"): {"pid": 777, "proc_started": 1.0}}
    sm = seams(git=git, scan=lambda ws: dirs, last_runs=lambda: runs,
               pid_alive=lambda pid, *a: True,
               peers_cached=lambda st_, now: [peer_entry(doc)],
               set_status=lambda *a, **k: pytest.fail("our own live run is not the peer's"))
    out = handoff.takeover(st, NOW, sm)
    assert out["taken"] == []


def test_takeover_notifies_once_when_approval_is_refused(tmp_path):
    st, dirs, git = takeover_setup(tmp_path, local_label="In progress")
    doc = peer_doc(NOW - timedelta(minutes=60), {"In progress": ["X_Directive.md"]})
    sent = []

    def refuse(repo, file, new, expected, **kw):
        if new == "Approved":
            return {"error": "Queued -> Approved is Robert's call; actor 'agentflow-tick' cannot make it"}
        return {"status": new}

    sm = seams(git=git, scan=lambda ws: dirs,
               peers_cached=lambda st_, now: [peer_entry(doc)], set_status=refuse)
    out = handoff.takeover(st, NOW, sm, notify=sent.append)
    assert out["refused"] and len(sent) == 1 and "cannot make it" in sent[0]
    out = handoff.takeover(st, NOW + timedelta(minutes=5), sm, notify=sent.append)
    assert len(sent) == 1                                 # same refusal is not re-sent


def test_the_takeover_requeue_chain_is_legal_for_the_tick_actor(tmp_path):
    """The real queue rules: agentflow-tick + the auto-retry marker drive
    Blocked -> Queued -> Approved; without the marker (or a second time) refused."""
    from directive_queue_mcp import queue_block as qb
    from directive_queue_mcp import store

    repo = tmp_path / "AgentFlow"
    f = repo / "docs" / "directives" / "X_Directive.md"
    f.parent.mkdir(parents=True)
    f.write_text("# X\n\n" + block_text("Blocked", [
        "2026-09-22 10:00 · dispatcher · Approved → In progress — dispatched devin on laptop",
        "2026-09-22 11:00 · agentflow-handoff · In progress → Blocked — handoff: continue on tower-b"]),
        encoding="utf-8")
    note = f"{handoff.AUTO_RETRY_PREFIX} takeover from Laptop: X_Directive.md"
    st = store.update_status(f, repo, "Queued", "Blocked", handoff.TAKEOVER_ACTOR, note=note)
    assert st.status == "Queued"
    st = store.update_status(f, repo, "Approved", "Queued", handoff.TAKEOVER_ACTOR, note=note)
    assert st.status == "Approved"

    # a directive whose log already holds the marker has spent its one retry
    text = block_text("Blocked", ["2026-09-22 09:00 · agentflow-tick · Blocked → Queued — auto-retry 1/1: x"])
    with pytest.raises(qb.TransitionError):
        qb.apply(text, "Queued", handoff.TAKEOVER_ACTOR, "now", note=note)


# --- flow wiring -------------------------------------------------------------------


def test_flow_autosaves_every_flow_and_takes_over_only_when_enabled(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(handoff, "autosave",
                        lambda st_, now, sm: calls.append("autosave") or {"pushed": []})
    monkeypatch.setattr(handoff, "takeover",
                        lambda st_, now, sm: calls.append("takeover") or {"taken": []})
    sm = SimpleNamespace(
        notifier=lambda st_: Notes(),
        watch=lambda st_, n: {"w": 1},
    )
    st_ = s(tmp_path, collective={"takeover": True})
    out = levels.flow(st_, {}, NOW, sm)                   # no accounts-ok: skips early
    assert calls == ["autosave"] and out["autosave"] == {"pushed": []}
    assert "takeover" not in out                          # queue section never reached

    st_ = s(tmp_path, collective={"takeover": True})
    st_.state_dir.mkdir(parents=True, exist_ok=True)
    (st_.state_dir / "accounts-ok").write_text(NOW.isoformat(), encoding="utf-8")
    full = dict(vars(sm))
    full.update(enough_ram=lambda st__: (True, ""),
                deps=lambda st__: SimpleNamespace(
                    directives=lambda: [], last_runs=lambda: {}, pid_alive=lambda p: False,
                    diagnose_run=lambda *a: None, set_status=lambda *a, **k: {},
                    redispatch=lambda *a: {}, prefer=lambda: ()))
    out = levels.flow(st_, {}, NOW, SimpleNamespace(**full))
    assert calls == ["autosave", "autosave", "takeover"]
    assert out["takeover"] == {"taken": []}


def test_flow_skips_takeover_when_not_configured(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(handoff, "autosave", lambda *a: {"pushed": []})
    monkeypatch.setattr(handoff, "takeover",
                        lambda *a: calls.append("takeover") or {"taken": []})
    st_ = s(tmp_path, collective={})
    out = levels.flow(st_, {}, NOW, SimpleNamespace(
        notifier=lambda st__: Notes(), watch=lambda st__, n: {"w": 1}))
    assert calls == [] and "takeover" not in out


# --- branch_published: the push the peer could not see ------------------------------


def capture_announce(monkeypatch):
    from directive_queue_mcp import relay
    sent = []
    monkeypatch.setattr(relay, "announce",
                        lambda kind, payload, **kw: sent.append((kind, payload)) or {})
    return sent


def test_a_pushed_branch_announces_branch_published_per_remote(tmp_path, monkeypatch):
    """The laptop's autosave push was invisible to the Tower for minutes
    (2026-09-23 split-publish); the announce event lands in seconds."""
    sent = capture_announce(monkeypatch)
    st = s(tmp_path)
    branch = "directive/agentflow-x-directive"
    dirs = [directive("AgentFlow", "X_Directive.md", "In progress", branch)]
    runs = {("agentflow", "x_directive.md"): {"pid": 10}}
    sm = seams(git=FakeGit(), scan=lambda ws: dirs, last_runs=lambda: runs)
    out = handoff.autosave(st, NOW, sm)
    assert len(out["pushed"]) == 2
    assert sent == [
        ("branch_published", {"repo": "AgentFlow", "branch": branch,
                              "sha": "abc1234def", "remote": "R1"}),
        ("branch_published", {"repo": "AgentFlow", "branch": branch,
                              "sha": "abc1234def", "remote": "R2"})]


def test_a_failed_push_announces_nothing(tmp_path, monkeypatch):
    sent = capture_announce(monkeypatch)
    st = s(tmp_path)
    branch = "directive/agentflow-x-directive"
    dirs = [directive("AgentFlow", "X_Directive.md", "In progress", branch)]
    runs = {("agentflow", "x_directive.md"): {"pid": 10}}
    sm = seams(git=FakeGit(), scan=lambda ws: dirs, last_runs=lambda: runs,
               push=lambda repo, url, refspec, gh_user=None: (url == "R2", "rejected"))
    handoff.autosave(st, NOW, sm)
    assert [p["remote"] for _, p in sent] == ["R2"]


def test_an_announce_failure_never_breaks_the_push(tmp_path, monkeypatch):
    from directive_queue_mcp import relay
    monkeypatch.setattr(relay, "announce",
                        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("down")))
    st = s(tmp_path)
    branch = "directive/agentflow-x-directive"
    dirs = [directive("AgentFlow", "X_Directive.md", "In progress", branch)]
    runs = {("agentflow", "x_directive.md"): {"pid": 10}}
    sm = seams(git=FakeGit(), scan=lambda ws: dirs, last_runs=lambda: runs)
    out = handoff.autosave(st, NOW, sm)
    assert len(out["pushed"]) == 2 and not out["failed"]


# --- resume brief (`agentflow handoff --resume-brief`) ------------------------------


def _ctx_sidecar(state_dir, cwd, session="sess-x", context=200000):
    """The context-latest.json record spend.refresh() writes for cwd's project."""
    from agentflow_budget import claude
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "context-latest.json").write_text(json.dumps(
        {claude.project_slug(cwd): {"session": session, "context": context,
                                    "model": "claude-opus-5-5", "ts": "t"}}),
        encoding="utf-8")


def test_resume_brief_writes_a_capped_file_and_returns_its_path(tmp_path):
    st = s(tmp_path)
    cwd = str(tmp_path / "proj")
    _ctx_sidecar(st.state_dir, cwd)
    path = handoff.resume_brief(st, cwd)
    assert path == st.state_dir / "resume-sess-x.md"
    text = path.read_text(encoding="utf-8")
    assert text.startswith("# Resume brief - session sess-x")
    assert len(text) <= handoff.RESUME_CAP


def test_resume_brief_is_none_without_a_ledger_record(tmp_path):
    st = s(tmp_path)
    _ctx_sidecar(st.state_dir, str(tmp_path / "other"))
    assert handoff.resume_brief(st, str(tmp_path / "proj")) is None


def test_resume_brief_clips_last_turns_under_the_cap(tmp_path):
    """A transcript's last turns fill the tail of the brief, newest kept; the
    whole file stays under cap even when the turns would overflow it."""
    from agentflow_budget import claude
    root = tmp_path / "claude"
    cwd = tmp_path / "proj"
    tdir = root / claude.project_slug(cwd)
    tdir.mkdir(parents=True)
    lines = []
    for i in range(10):
        lines.append(json.dumps({"type": "user",
                                 "message": {"content": f"question {i} " + "x" * 300}}))
        lines.append(json.dumps({"type": "assistant",
                                 "message": {"content": [{"type": "text",
                                                          "text": "a" * 500}]}}))
    (tdir / "sess-x.jsonl").write_text("\n".join(lines), encoding="utf-8")
    # name "qq": the in-flight filter suffix matches no real STATUS.md row, so
    # the head stays small and the cap binds on the turns, not the header.
    st = s(tmp_path, name="qq", budget={"claude_roots": [str(root)]},
           dispatch_logs=tmp_path / "dl")
    _ctx_sidecar(st.state_dir, str(cwd))
    path = handoff.resume_brief(st, str(cwd), cap=1200)
    text = path.read_text(encoding="utf-8")
    assert len(text) <= 1200
    assert "## Last turns" in text
    assert "question 9" in text and "question 0" not in text   # newest kept, oldest dropped


def test_cli_resume_brief_prints_the_path(tmp_path, monkeypatch, capsys):
    import os
    from agentflow_budget import claude
    from agentflow_loop import cli
    (tmp_path / "ws").mkdir()
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f"""
[install]
name = "t"
workspace = "{(tmp_path / 'ws').as_posix()}"
state_dir = "{(tmp_path / 'state').as_posix()}"
[approvers]
humans = ["robert"]
[accounts.claude]
auth_method = "claude.ai"
org_id = "o"
[accounts.devin]
team_id = "d"
[budget]
claude_roots = []
devin_sessions_db = "{(tmp_path / 'no-such-sessions.db').as_posix()}"
openclaw_db = "{(tmp_path / 'no-such-modelcatalog.db').as_posix()}"
""", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    cwd = tmp_path / "proj"
    monkeypatch.setattr(os, "getcwd", lambda: str(cwd))
    state = tmp_path / "state"
    state.mkdir()
    (state / "budget.json").write_text(json.dumps({"v": 4, "context": {
        "sess-x": {"project": claude.project_slug(cwd), "parent": "", "work": "",
                   "parent_confidence": "",
                   "turns": [{"ts": "t", "model": "m", "context": 1000,
                              "output": 1}]}}}), encoding="utf-8")
    assert cli.main(["handoff", "--resume-brief"]) == 0
    out = capsys.readouterr().out
    assert "resume brief ->" in out and "resume-sess-x.md" in out
    assert (state / "resume-sess-x.md").exists()
    # no ledger record for the cwd: the flag exits 1 without writing a file
    monkeypatch.setattr(os, "getcwd", lambda: str(tmp_path / "nowhere"))
    assert cli.main(["handoff", "--resume-brief"]) == 1
    assert "no context record" in capsys.readouterr().out
