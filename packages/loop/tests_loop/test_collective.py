"""collective.build / collective.publish_if_changed: this install's status document (spec C1-C3)."""

import json
import subprocess
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import collective, collective_publish, config, power, pushing

NOW = datetime(2026, 9, 21, 12, 0)
STATUS_MD = """# Build status

## In flight

| What | Who | Branch | Notes |
|---|---|---|---|
| Budget tracking | Laptop Claude | - | claimed 2026-09-21 |
| Tower work | Tower Claude | feature/x | claimed 2026-09-21 |

## Other
"""


def s(tmp_path, **kw):
    sd = tmp_path / "state"
    base = dict(name="personal-laptop", workspace=tmp_path / "ws", state_dir=sd,
                log_file=sd / "agentflow.log", protected=frozenset({"Protected"}),
                pulse=config.Pulse(tasks=("AgentFlow Chat",)), budget={},
                collective={"enabled": True, "label": "Laptop"},
                log_dir=tmp_path / "dispatch_logs",     # self_work.local_picture's
                                                        # costs.jsonl dir - never the
                                                        # real install's ledger
                notifier="agentflow_loop.notify:FileNotifier")
    base.update(kw)
    return SimpleNamespace(**base)


class Notes:
    def __init__(self):
        self.lines = []

    def notify(self, text, *, urgent=False):
        self.lines.append(text)
        return "sent"


class FakeGit:
    """(code, out) git fake for build(): head, behind and STATUS.md at HEAD."""

    def __init__(self, head="a1b2c3d", behind="2", behind_code=0, status_md=STATUS_MD):
        self.head, self.behind, self.behind_code = head, behind, behind_code
        self.status_md = status_md
        self.calls = []

    def __call__(self, repo, *args, input_text=None):
        self.calls.append(args)
        if args == ("rev-parse", "--short", "HEAD"):
            return 0, self.head
        if args == ("rev-list", "--count", "HEAD..origin/main"):
            return self.behind_code, self.behind
        if args == ("show", "HEAD:STATUS.md"):
            return 0, self.status_md
        raise AssertionError(f"unexpected git call: {args}")


def seams(**kw):
    base = dict(
        git=FakeGit(),
        task_state=lambda name: "Running",
        scan=lambda ws: [],
        last_runs=lambda: {},
        pid_alive=lambda pid, proc_started=None: False,
        push=lambda repo, url, refspec, gh_user=None: (True, ""),
        budget_lines=lambda st: [],
        notifier=lambda st: Notes(),
        free_ram=lambda: 18.0,
        cpu_pct=lambda: 10.0,
        spend_current=lambda st: {},
    )
    base.update(kw)
    return SimpleNamespace(**base)


def directive(repo, name, label):
    return SimpleNamespace(repo=repo, path=Path(name), queue_label=label)


# --- build ------------------------------------------------------------------


def test_build_fills_every_field_of_the_document(tmp_path):
    st = s(tmp_path, budget={"some": "config"})
    st.state_dir.mkdir(parents=True)
    (st.state_dir / "levels.json").write_text(
        json.dumps({"next": {"flow": "2099-01-01T00:00:00"},
                    "last": {"flow": "2026-09-21T11:55:00", "liveness": "2026-09-21T11:58:00"}}),
        encoding="utf-8")
    st.log_file.write_text(
        "2026-09-21 11:30:00 levels flow failed: boom\n"
        "2026-09-21 11:45:00 pulse: all quiet\n"
        "2026-09-21 08:00:00 update: an old error outside the window\n",
        encoding="utf-8")
    directives = [
        directive("AgentFlow", "X_Directive.md", "In progress"),
        directive("AgentFlow", "Y_Directive.md", "Review"),
        directive("OtherRepo", "Secret_Thing.md", "In progress"),
        directive("Protected", "P.md", "In progress"),          # protected: invisible
        directive("AgentFlow", "Not_Mine.md", "Queued"),        # no run record here: not ours
    ]
    runs = {
        ("agentflow", "x_directive.md"): {"pid": 10, "started": "2026-09-21T11:50:00",
                                          "agent": "claude-laptop", "lane": "haiku",
                                          "model": "claude-haiku-4-5-20251001"},
        ("agentflow", "y_directive.md"): {"pid": 11, "started": "2026-09-21T09:00:00"},
        ("otherrepo", "secret_thing.md"): {"pid": 12, "started": "2026-09-21T10:00:00"},
        ("protected", "p.md"): {"pid": 13, "started": "2026-09-21T10:00:00"},
    }
    sm = seams(scan=lambda ws: directives, last_runs=lambda: runs,
               pid_alive=lambda pid, proc_started=None: pid in (10, 12),
               budget_lines=lambda st_: ["Claude: ~40% of this window used (est.)"])
    doc = collective.build(st, NOW, sm)

    assert doc["install"] == "personal-laptop" and doc["label"] == "Laptop"
    assert doc["updated_at"] == NOW.isoformat()
    assert doc["head"] == "a1b2c3d" and doc["behind"] == 2
    # last-run times, not next-run times; a level that never ran is null
    assert doc["pulse"] == {"liveness": "2026-09-21T11:58:00", "flow": "2026-09-21T11:55:00",
                            "attention": None, "full": None}
    assert doc["servers"] == {"AgentFlow Chat": "Running"}
    # live runs this install started, AgentFlow by repo/file so the peer sees the claim
    # (agent/lane/model ride the entry: "claude-laptop · haiku" is a peer-visible fact)
    assert doc["runs"] == {"agentflow": [{"repo": "AgentFlow", "file": "X_Directive.md",
                                          "since": "2026-09-21T11:50:00",
                                          "agent": "claude-laptop", "lane": "haiku",
                                          "model": "claude-haiku-4-5-20251001"}],
                           "other_count": 1}
    # queue: directives whose last run record is this install's
    assert doc["queue"]["agentflow"] == {"Approved": [], "In progress": ["X_Directive.md"],
                                         "Review": ["Y_Directive.md"], "Blocked": []}
    assert doc["queue"]["other"] == {"Approved": 0, "In progress": 1, "Review": 0, "Blocked": 0}
    assert doc["budget"] == ["Claude: ~40% of this window used (est.)"]
    # only this install's rows
    assert doc["inflight"] == ["Budget tracking - Laptop Claude"]
    assert doc["last_error"] == "2026-09-21 11:30:00 levels flow failed: boom"


def test_build_publishes_the_power_mode(tmp_path):
    """The dimmed state is visible to the peer: mode + expiry ride the document,
    and set_by/reason with it so a peer can tell a human's `low` from the
    liveness loop's own auto-detected `gaming`."""
    st = s(tmp_path)
    power.set_mode(st, "low", for_=timedelta(minutes=90), set_by="cli", now=NOW)
    doc = collective.build(st, NOW, seams())
    assert doc["power"]["mode"] == "low"
    assert doc["power"]["until"] == (NOW + timedelta(minutes=90)).isoformat()
    assert doc["power"]["set_by"] == "cli" and doc["power"]["reason"] is None
    # an auto-detected gaming mode publishes its provenance
    power.set_mode(st, "gaming", set_by="auto-detect",
                   reason="fullscreen (QUNS=3)", now=NOW)
    doc = collective.build(st, NOW, seams())
    assert doc["power"] == {"mode": "gaming", "until": None,
                            "set_by": "auto-detect", "reason": "fullscreen (QUNS=3)",
                            "beat_minutes": 5.0}
    # and a normal install publishes normal, never an absent key
    power.set_mode(st, "normal", now=NOW)
    doc = collective.build(st, NOW, seams())
    assert doc["power"] == {"mode": "normal", "until": None, "set_by": None,
                            "reason": None, "beat_minutes": 5.0}
    # a max boost arrives unchanged: mode, expiry and the tightened beat
    power.set_mode(st, "max", for_=timedelta(hours=2), set_by="cli", now=NOW)
    doc = collective.build(st, NOW, seams())
    assert doc["power"]["mode"] == "max"
    assert doc["power"]["until"] == (NOW + timedelta(hours=2)).isoformat()
    assert doc["power"]["beat_minutes"] == 3.0

    # adaptive publishes intent and effect: the recorded mode plus the band in force
    st.power = {"adaptive_enter_s": 0, "adaptive_exit_s": 0}
    power.set_mode(st, "adaptive", set_by="cli", now=NOW)
    power.adaptive_step(st, {}, 8.5, 20.0, NOW)
    doc = collective.build(st, NOW, seams())
    assert doc["power"]["mode"] == "adaptive" and doc["power"]["effective"] == "full"


def test_build_publishes_the_focus_record(tmp_path):
    """A peer's follow_focus read adopts exactly this: the focused project and
    its effective level - null when the install is unfocused (hyper-focus §2.1)."""
    from agentflow_loop import focus_state
    st = s(tmp_path)
    board = tmp_path / "projects.yaml"
    board.write_text("focus: Alpha\nprojects:\n"
                     "  - {name: Alpha, tier: active, repo: me/Alpha}\n", encoding="utf-8")
    st.board_file = board
    doc = collective.build(st, NOW, seams())
    assert doc["focus"] == {"project": "Alpha", "level": "soft",
                            "until": None, "set_by": None}
    focus_state.set_level(st, "hyper", for_=timedelta(hours=8), set_by="cli", now=NOW)
    doc = collective.build(st, NOW, seams())
    assert doc["focus"] == {"project": "Alpha", "level": "hyper",
                            "until": (NOW + timedelta(hours=8)).isoformat(), "set_by": "cli"}


def test_build_publishes_no_focus_when_unfocused(tmp_path):
    st = s(tmp_path)
    st.board_file = tmp_path / "missing.yaml"          # unreadable board: null, never an error
    doc = collective.build(st, NOW, seams())
    assert doc["focus"] is None


def test_build_never_names_other_repos(tmp_path):
    directives = [directive("OtherRepo", "Secret_Thing.md", "In progress")]
    runs = {("otherrepo", "secret_thing.md"): {"pid": 12, "started": "2026-09-21T10:00:00"}}
    sm = seams(scan=lambda ws: directives, last_runs=lambda: runs,
               pid_alive=lambda pid, proc_started=None: True)
    doc = json.dumps(collective.build(s(tmp_path), NOW, sm))
    assert "Secret_Thing" not in doc and "OtherRepo" not in doc


def test_build_reports_behind_none_when_the_count_fails(tmp_path):
    git = FakeGit(behind_code=128, behind="fatal: no upstream")
    doc = collective.build(s(tmp_path), NOW, seams(git=git))
    assert doc["behind"] is None


def test_build_tolerates_missing_state_and_log(tmp_path):
    doc = collective.build(s(tmp_path), NOW, seams())
    assert doc["pulse"] == {"liveness": None, "flow": None, "attention": None, "full": None}
    assert doc["last_error"] == "" and doc["budget"] == []


# --- self_work (work-prioritization spec §6) ------------------------------------

_DIRECTIVE_BLOCK = """# {file}

<!-- queue:start -->
## Queue

| Field | Value |
|---|---|
| Status | Review |
| Assigned to | devin-tower |
{extra}<!-- queue:end -->
"""


def _directive(workspace, name, policy=None):
    path = workspace / "AgentFlow" / "docs" / "directives" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    extra = f"| Policy | {policy} |\n" if policy else ""
    path.write_text(_DIRECTIVE_BLOCK.format(file=name, extra=extra), encoding="utf-8")


def _write_costs(st, records):
    st.log_dir.mkdir(parents=True, exist_ok=True)
    (st.log_dir / "costs.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


def test_build_publishes_the_self_work_block(tmp_path):
    """The document carries this install's OWN local ledger totals - what a
    peer's _self_work_hold sums into the harness-wide share (spec §6)."""
    st = s(tmp_path)
    _directive(st.workspace, "Self_Directive.md", policy="backlog")
    _directive(st.workspace, "Human_Directive.md")               # no Policy row
    _write_costs(st, [
        {"repo": "AgentFlow", "file": "Self_Directive.md", "wall_minutes": 30,
         "ended": "2026-09-21T11:00:00", "outcome": "review"},
        {"repo": "AgentFlow", "file": "Human_Directive.md", "wall_minutes": 70,
         "ended": "2026-09-21T10:00:00", "outcome": "review"},
    ])
    doc = collective.build(st, NOW, seams())
    assert doc["self_work"] == {"self_minutes": 30.0, "total_minutes": 100.0}


def test_build_publishes_zero_self_work_on_an_empty_ledger(tmp_path):
    doc = collective.build(s(tmp_path), NOW, seams())
    assert doc["self_work"] == {"self_minutes": 0.0, "total_minutes": 0.0}


# --- capacity (spec: docs/superpowers/specs/2026-09-23-capacity-sharing.md) -----


def capacity_settings(tmp_path, **kw):
    base = dict(name="personal-laptop", workspace=tmp_path / "ws",
                state_dir=tmp_path / "state",
                limits=SimpleNamespace(max_concurrent_agents=2, agent_ram_gb=3.0,
                                       min_free_ram_gb=4.0, solo_hours=""))
    base.update(kw)
    return s(tmp_path, **base)


def test_build_publishes_the_capacity_block(tmp_path):
    """Every field: free RAM, live-pid count and effective slot count via
    admission's own helpers, accepts, the budget summary, busy_until, notes."""
    st = capacity_settings(
        tmp_path, budget={"some": "config"},
        collective={"enabled": True, "label": "Laptop",
                    "accepts": ["devin", "tobor"], "capacity_notes": "service live 9-17"})
    dirs = [SimpleNamespace(repo="AgentFlow", path=Path("X.md"),
                            status="In progress", queue_label="In progress"),
            SimpleNamespace(repo="AgentFlow", path=Path("Y.md"),
                            status="In progress", queue_label="In progress")]
    runs = {("agentflow", "x.md"): {"pid": 10}, ("agentflow", "y.md"): {"pid": 11}}
    picture = {"agents": [
        {"agent": "devin", "ceilings": {"max_minutes_per_day": 240},
         "minutes_today": 60.0},
        {"agent": "claude", "ledgers": {"seven_day": {"pct": 41.0}}}]}
    sm = seams(scan=lambda ws: dirs, last_runs=lambda: runs,
               pid_alive=lambda pid, proc_started=None: pid == 10,  # y's pid is dead
               free_ram=lambda: 18.0, spend_current=lambda st_: picture)
    cap = collective.build(st, NOW, sm)["capacity"]
    assert cap["free_ram_mb"] == 18432                        # free_ram_gb * 1024
    assert cap["agents_running"] == 1                         # only the live pid
    assert cap["agents_max"] == 2                             # admission.effective_limit
    assert cap["min_free_ram_mb"] == 4096                     # the install's own floor
    assert cap["accepts"] == ["devin", "tobor"]
    assert cap["budget_headroom"] == {"devin_minutes_left": 180,
                                      "claude_window_pct": 0.41}
    assert "busy_until" not in cap
    assert cap["notes"] == "service live 9-17"


def test_capacity_omits_a_field_whose_probe_fails(tmp_path):
    """A missing measurement is omitted, never fabricated."""
    st = capacity_settings(tmp_path)

    def boom():
        raise OSError("no probe")

    cap = collective.build(st, NOW, seams(free_ram=boom))["capacity"]
    assert "free_ram_mb" not in cap
    # admission fails its own RAM slot check closed to one - the published
    # agents_max is that honest answer, not a guess
    assert cap["agents_max"] == 1


def test_capacity_defaults_accepts_to_the_unscoped_devin_lane(tmp_path):
    cap = collective.build(s(tmp_path), NOW, seams())["capacity"]
    assert cap["accepts"] == ["devin"]


def test_capacity_publishes_busy_until_inside_solo_hours(tmp_path):
    """Inside the solo_hours window the install is pinned to one slot - the
    document carries the window's end so peers see busy, not why."""
    st = capacity_settings(
        tmp_path,
        limits=SimpleNamespace(max_concurrent_agents=2, agent_ram_gb=3.0,
                               min_free_ram_gb=4.0, solo_hours="11:00-13:00"))
    cap = collective.build(st, NOW, seams())["capacity"]   # NOW is 12:00
    assert cap["busy_until"] == NOW.replace(hour=13, minute=0).isoformat()
    assert cap["agents_max"] == 1                            # the solo pin, published


def test_a_handed_off_directive_lists_under_blocked_without_a_run_record(tmp_path):
    """The balance handoff writes Approved -> Blocked with a 'handoff:' note and
    never runs here - but the receiving install's takeover scans this list for
    exactly that record, so the document must still carry it."""
    handed = directive("AgentFlow", "Handed_Off.md", "Blocked")
    handed.queue_log = ("2026-09-23 12:00 · agentflow-balance · "
                        "Approved → Blocked — handoff: continue on Tower",)
    plain = directive("AgentFlow", "Plain_Blocked.md", "Blocked")
    plain.queue_log = ("2026-09-23 12:00 · robert-claude · "
                       "In progress → Blocked — done for now",)
    sm = seams(scan=lambda ws: [handed, plain])
    doc = collective.build(s(tmp_path), NOW, sm)
    assert doc["queue"]["agentflow"]["Blocked"] == ["Handed_Off.md"]


# --- publish_if_changed -------------------------------------------------------


def live_git(repo, *args, input_text=None):
    kw = {"input": input_text.encode("utf-8")} if input_text is not None \
        else {"stdin": subprocess.DEVNULL}
    r = subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                       capture_output=True, **kw)
    return r.returncode, (r.stdout + r.stderr).decode("utf-8", errors="replace").strip()


def must(repo, *args):
    code, out = live_git(repo, *args)
    assert code == 0, f"git {' '.join(str(a) for a in args)}: {out}"
    return out


def make_repo(tmp_path):
    repo = tmp_path / "repo"
    must(tmp_path, "init", "-q", "-b", "main", str(repo))
    (repo / "STATUS.md").write_text(STATUS_MD, encoding="utf-8")
    must(repo, "add", ".")
    must(repo, "commit", "-q", "-m", "init")
    return repo


def live_seams(notes, **kw):
    base = dict(git=live_git, push=pushing.push, task_state=lambda name: "Running",
                scan=lambda ws: [], last_runs=lambda: {}, pid_alive=lambda pid, proc_started=None: False,
                budget_lines=lambda st: [], notifier=lambda st: notes,
                free_ram=lambda: 18.0, cpu_pct=lambda: 10.0,
                spend_current=lambda st: {})
    base.update(kw)
    return SimpleNamespace(**base)


def publish_settings(tmp_path, remotes, **kw):
    return s(tmp_path, collective={"enabled": True, "label": "Laptop",
                                   "publish_remotes": remotes, **kw})


def status_commit(repo, doc, *parents):
    """One status snapshot commit in `repo`, using the same plumbing shape as production."""
    git = SimpleNamespace(run=live_git)
    tree = collective._status_tree(repo, doc, git)
    assert tree
    args = ["commit-tree", tree, "-m", f"status {doc.get('updated_at', '')}"]
    for parent in parents:
        args += ["-p", parent]
    return must(repo, *args)


def remote_status_doc(install, updated_at):
    """The minimum schema-valid remote tip document for these publish tests."""
    return {"install": install, "label": "Test Install", "updated_at": updated_at}


def test_publish_commits_status_json_and_pushes_to_each_remote(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    r1, r2 = tmp_path / "r1.git", tmp_path / "r2.git"
    must(tmp_path, "init", "-q", "--bare", str(r1))
    must(tmp_path, "init", "-q", "--bare", str(r2))
    monkeypatch.setattr(collective, "REPO_ROOT", repo)
    st = publish_settings(tmp_path, [{"url": str(r1), "gh_user": None}, {"url": str(r2)}])

    out = collective.publish_if_changed(st, NOW, live_seams(Notes()))
    assert out["published"] and sorted(out["pushed"]) == sorted([str(r1), str(r2)])
    assert out["failed"] == []

    sha = must(repo, "rev-parse", "refs/heads/status/personal-laptop")
    for remote in (r1, r2):
        assert must(remote, "rev-parse", "refs/heads/status/personal-laptop") == sha
    # status.json is the only file, holding the document
    assert must(repo, "ls-tree", "--name-only", "refs/heads/status/personal-laptop") == "status.json"
    doc = json.loads(must(repo, "show", "refs/heads/status/personal-laptop:status.json"))
    assert doc["install"] == "personal-laptop" and doc["updated_at"] == NOW.isoformat()
    # the capacity block rides the real published document
    assert doc["capacity"]["free_ram_mb"] == 18432
    assert doc["capacity"]["accepts"] == ["devin"]
    # the checkout was never touched
    assert must(repo, "status", "--porcelain") == ""
    assert must(repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"


def test_publish_skips_when_the_document_is_unchanged(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    monkeypatch.setattr(collective, "REPO_ROOT", repo)
    st = publish_settings(tmp_path, [])
    out = collective.publish_if_changed(st, NOW, live_seams(Notes()))
    assert out["published"]
    out = collective.publish_if_changed(st, NOW + timedelta(minutes=5), live_seams(Notes()))
    assert out == {"published": False, "pushed": [], "failed": []}
    assert must(repo, "rev-list", "--count", "refs/heads/status/personal-laptop") == "1"


def test_publish_republishes_on_the_heartbeat_even_unchanged(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    monkeypatch.setattr(collective, "REPO_ROOT", repo)
    st = publish_settings(tmp_path, [], heartbeat_minutes=60)
    sm = live_seams(Notes())
    collective.publish_if_changed(st, NOW, sm)
    out = collective.publish_if_changed(st, NOW + timedelta(minutes=61), sm)
    assert out["published"]     # same content, heartbeat due: a fresh commit
    assert must(repo, "rev-list", "--count", "refs/heads/status/personal-laptop") == "2"


def test_publish_republishes_when_the_fingerprint_changes(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    monkeypatch.setattr(collective, "REPO_ROOT", repo)
    st = publish_settings(tmp_path, [])
    state = {"task": "Running"}
    sm = live_seams(Notes(), task_state=lambda name: state["task"])
    collective.publish_if_changed(st, NOW, sm)
    state["task"] = "Ready"                          # the document changed
    out = collective.publish_if_changed(st, NOW + timedelta(minutes=5), sm)
    assert out["published"]
    assert must(repo, "rev-list", "--count", "refs/heads/status/personal-laptop") == "2"


def test_a_failed_push_is_logged_and_notified_once_per_hour(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    monkeypatch.setattr(collective, "REPO_ROOT", repo)
    missing = str(tmp_path / "missing.git")
    st = publish_settings(tmp_path, [{"url": missing, "gh_user": None}])
    notes = Notes()
    state = {"task": "Running"}
    sm = live_seams(notes, task_state=lambda name: state["task"])

    out = collective.publish_if_changed(st, NOW, sm)
    assert out["published"] and out["failed"] == [missing]
    assert len(notes.lines) == 1 and missing in notes.lines[0]
    # the local commit stands; a changed fingerprint republishes but does not re-notify
    state["task"] = "Ready"
    out = collective.publish_if_changed(st, NOW + timedelta(minutes=5), sm)
    assert out["published"] and out["failed"] == [missing] and len(notes.lines) == 1
    # the heartbeat republishes an unchanged document and re-announces the failure
    out = collective.publish_if_changed(st, NOW + timedelta(minutes=70), sm)
    assert out["published"] and len(notes.lines) == 2
    log = (st.state_dir / "agentflow.log").read_text(encoding="utf-8")
    assert "collective: push to" in log


def test_update_ref_compare_and_set_retries_instead_of_overwriting(tmp_path):
    """A publisher that slips past the lock cannot overwrite a sibling commit:
    the pinned update-ref fails, and the retry chains onto the competing tip."""
    repo = make_repo(tmp_path)
    install = "personal-laptop"
    ref = collective._remote_ref(install)
    base = collective._commit(repo, install, {"updated_at": "base"},
                              SimpleNamespace(run=live_git))
    assert base
    competitor = status_commit(repo, {"updated_at": "competitor"}, base)
    attempted, fired = [], False

    def racing_git(repo_, *args, input_text=None):
        nonlocal fired
        if (not fired and len(args) >= 4
                and args[:2] == ("update-ref", ref) and args[3] == base):
            fired = True
            attempted.append(args[2])
            code, out = live_git(repo_, "update-ref", ref, competitor, base)
            assert code == 0, out
        return live_git(repo_, *args, input_text=input_text)

    final = collective._commit(repo, install, {"updated_at": "ours"},
                               SimpleNamespace(run=racing_git))
    assert fired and final and attempted
    assert attempted[0] != final                         # the losing commit was dropped
    assert must(repo, "rev-parse", ref) == final
    assert must(repo, "show", "-s", "--format=%P", final) == competitor
    assert must(repo, "merge-base", "--is-ancestor", competitor, final) == ""


def test_the_publish_lock_covers_commit_and_push_integration(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    remote = tmp_path / "remote.git"
    must(tmp_path, "init", "-q", "--bare", str(remote))
    monkeypatch.setattr(collective, "REPO_ROOT", repo)
    st = publish_settings(tmp_path, [str(remote)])
    events = []

    @contextmanager
    def lock(settings):
        events.append("enter")
        yield
        events.append("exit")

    def push(repo_, url, refspec, gh_user=None):
        events.append("push")
        return True, ""

    out = collective.publish_if_changed(st, NOW, live_seams(Notes(), push=push,
                                                            publish_lock=lock))
    assert out["published"] and events == ["enter", "push", "exit"]


def test_the_remote_probe_uses_the_publish_remotes_gh_account(tmp_path, monkeypatch):
    """Preflight reads need the same scoped credentials as the push itself; otherwise
    a private remote that pushing.push could reach would fail before the push."""
    repo = make_repo(tmp_path)
    remote = tmp_path / "remote.git"
    must(tmp_path, "init", "-q", "--bare", str(remote))
    monkeypatch.setattr(collective, "REPO_ROOT", repo)
    install = "personal-laptop"
    ref = collective._remote_ref(install)
    base = status_commit(repo, remote_status_doc(install, "base"))
    must(repo, "update-ref", ref, base, "")
    must(repo, "push", "-q", str(remote), f"{base}:{ref}")
    st = publish_settings(
        tmp_path, [{"url": str(remote), "gh_user": "other-account"}])
    seen, push_users = [], []

    # The env-carrying probes go through the non-port git_env seam, never the
    # Git port surface (seams.git -> Git.run keeps run(repo, *args, input_text)).
    def spy_git_env(repo_, *args, input_text=None, env_extra=None):
        seen.append((args, env_extra))
        return live_git(repo_, *args, input_text=input_text)

    def gh_token(user):
        assert user == "other-account"
        return "probe-token", ""

    def push(repo_, url, refspec, gh_user=None):
        push_users.append(gh_user)
        return True, ""

    out = collective.publish_if_changed(
        st, NOW, live_seams(Notes(), git_env=spy_git_env, push=push,
                            gh_token=gh_token))

    assert out["published"] and out["pushed"] == [str(remote)]
    assert push_users == ["other-account"]
    probes = [(args, env) for args, env in seen
              if "ls-remote" in args or ("fetch" in args and str(remote) in args)]
    assert len(probes) >= 2                           # ls-remote plus the exact-tip fetch
    for args, env in probes:
        assert "credential.helper=!gh auth git-credential" in args
        assert env and env.get("GH_TOKEN") == "probe-token"


def test_a_publisher_that_waited_on_the_lock_does_not_add_a_same_parent_sibling(
        tmp_path, monkeypatch):
    """The state check runs again after lock acquisition: the publisher that
    waited sees the winner's fingerprint and never commits the sibling the old
    blind update-ref race produced."""
    repo = make_repo(tmp_path)
    monkeypatch.setattr(collective, "REPO_ROOT", repo)
    st = publish_settings(tmp_path, [])
    sm = live_seams(Notes())

    @contextmanager
    def winner_wrote_while_we_waited(settings):
        doc = collective.build(st, NOW, sm)
        collective._save_state(
            st.state_dir / collective.STATE_FILE,
            {"fingerprint": collective._fingerprint(doc), "published_at": NOW.isoformat()})
        yield

    out = collective.publish_if_changed(
        st, NOW, live_seams(Notes(), publish_lock=winner_wrote_while_we_waited))
    assert out == {"published": False, "pushed": [], "failed": []}
    code, _ = live_git(repo, "rev-parse", "--verify", "-q",
                       collective._remote_ref("personal-laptop"))
    assert code != 0                                     # no sibling commit exists


def test_a_remote_advance_is_integrated_as_a_two_parent_snapshot_without_force(
        tmp_path, monkeypatch):
    """The broken towera shape: local and remote are siblings. The push loses
    once, fetches the moved remote tip, and retries with one merge commit whose
    tree is exactly the current snapshot - never a force-push."""
    repo = make_repo(tmp_path)
    remote = tmp_path / "remote.git"
    must(tmp_path, "init", "-q", "--bare", str(remote))
    monkeypatch.setattr(collective, "REPO_ROOT", repo)
    st = publish_settings(tmp_path, [str(remote)])
    install = "personal-laptop"
    ref = collective._remote_ref(install)
    base = status_commit(repo, remote_status_doc(install, "base"))
    must(repo, "update-ref", ref, base, "")
    must(repo, "push", "-q", str(remote), f"{base}:{ref}")
    sm = live_seams(Notes(), task_state=lambda name: "Ready")
    calls, moved = [], {}

    def racing_push(repo_, url, refspec, gh_user=None):
        calls.append(refspec)
        if len(calls) == 1:
            remote_doc = remote_status_doc(install, "2026-09-21T12:04:00")
            moved["tip"] = status_commit(repo, remote_doc, base)
            must(repo, "push", "-q", url, f"{moved['tip']}:{ref}")
        return pushing.push(repo_, url, refspec, gh_user)

    sm.push = racing_push
    out = collective.publish_if_changed(st, NOW + timedelta(minutes=5), sm)

    assert out["published"] and out["pushed"] == [str(remote)] and out["failed"] == []
    assert len(calls) == 2                               # reject, integrate, fast-forward retry
    assert all(not refspec.startswith("+") and "force" not in refspec for refspec in calls)
    final = must(repo, "rev-parse", ref)
    assert must(remote, "rev-parse", ref) == final
    parents = must(repo, "show", "-s", "--format=%P", final).split()
    assert len(parents) == 2 and parents[1] == moved["tip"]
    assert must(repo, "rev-parse", f"{parents[0]}^{{tree}}") == \
        must(repo, "rev-parse", f"{final}^{{tree}}")
    doc = json.loads(must(repo, "show", f"{final}:status.json"))
    assert doc["install"] == install and doc["servers"]["AgentFlow Chat"] == "Ready"


def test_a_remote_that_keeps_advancing_is_reported_not_overwritten(tmp_path, monkeypatch):
    """The fetch/integrate/push retry is bounded: a remote that wins every race
    is left intact after PUBLISH_REMOTE_RETRIES attempts instead of being
    overwritten or chased forever."""
    repo = make_repo(tmp_path)
    remote = tmp_path / "remote.git"
    must(tmp_path, "init", "-q", "--bare", str(remote))
    monkeypatch.setattr(collective, "REPO_ROOT", repo)
    st = publish_settings(tmp_path, [str(remote)])
    install = "personal-laptop"
    ref = collective._remote_ref(install)
    base = status_commit(repo, remote_status_doc(install, "base"))
    must(repo, "update-ref", ref, base, "")
    must(repo, "push", "-q", str(remote), f"{base}:{ref}")
    sm = live_seams(Notes(), task_state=lambda name: "Ready")
    calls, remote_tip = [], base

    def always_losing_push(repo_, url, refspec, gh_user=None):
        nonlocal remote_tip
        calls.append(refspec)
        remote_tip = status_commit(
            repo, remote_status_doc(install, f"remote-{len(calls)}"), remote_tip)
        must(repo, "push", "-q", url, f"{remote_tip}:{ref}")
        return pushing.push(repo_, url, refspec, gh_user)

    sm.push = always_losing_push
    out = collective.publish_if_changed(st, NOW + timedelta(minutes=5), sm)

    assert out["published"] and out["pushed"] == [] and out["failed"] == [str(remote)]
    assert len(calls) == collective_publish.PUBLISH_REMOTE_RETRIES
    assert all(not refspec.startswith("+") for refspec in calls)
    assert must(remote, "rev-parse", ref) == remote_tip
    local_tip = must(repo, "rev-parse", ref)
    code, _ = live_git(repo, "merge-base", "--is-ancestor", remote_tip, local_tip)
    assert code == 1                                   # the last remote tip was not overwritten


def test_an_already_diverged_remote_self_heals_before_the_first_push(tmp_path, monkeypatch):
    """The live towera repair path: local and remote are already siblings when
    the next publish starts. Preflight integration merges those exact tips and the
    first push is a fast-forward - no one-time force or history repair needed."""
    repo = make_repo(tmp_path)
    remote = tmp_path / "remote.git"
    must(tmp_path, "init", "-q", "--bare", str(remote))
    monkeypatch.setattr(collective, "REPO_ROOT", repo)
    st = publish_settings(tmp_path, [str(remote)])
    install = "personal-laptop"
    ref = collective._remote_ref(install)
    base = status_commit(repo, remote_status_doc(install, "base"))
    must(repo, "update-ref", ref, base, "")
    must(repo, "push", "-q", str(remote), f"{base}:{ref}")
    sibling = status_commit(repo, remote_status_doc(install, "remote-sibling"), base)
    must(repo, "push", "-q", str(remote), f"{sibling}:{ref}")
    sm = live_seams(Notes(), task_state=lambda name: "Ready")
    calls = []

    def push(repo_, url, refspec, gh_user=None):
        calls.append(refspec)
        return pushing.push(repo_, url, refspec, gh_user)

    sm.push = push
    out = collective.publish_if_changed(st, NOW + timedelta(minutes=5), sm)

    assert out["published"] and out["failed"] == [] and len(calls) == 1
    final = must(repo, "rev-parse", ref)
    assert must(remote, "rev-parse", ref) == final
    parents = must(repo, "show", "-s", "--format=%P", final).split()
    assert len(parents) == 2 and parents[1] == sibling
    assert calls == [f"{ref}:{ref}"] and not calls[0].startswith("+")


def test_a_previously_published_remote_ref_that_disappears_is_ambiguous(tmp_path):
    """Deletion is ambiguous history too: a known published tip is never silently
    recreated as though the remote had simply been empty."""
    repo = make_repo(tmp_path)
    remote = tmp_path / "remote.git"
    must(tmp_path, "init", "-q", "--bare", str(remote))
    install = "personal-laptop"
    ref = collective._remote_ref(install)
    base = status_commit(repo, remote_status_doc(install, "base"))
    tracking = collective_publish._tracking_ref(str(remote), ref)
    must(repo, "update-ref", tracking, base, "")

    tip, problem = collective_publish._remote_tip(repo, str(remote), ref, SimpleNamespace(run=live_git))

    assert tip is None and "disappeared" in problem and "refusing to recreate" in problem


def test_a_rewritten_remote_status_history_is_ambiguous_and_never_pushed(
        tmp_path, monkeypatch):
    """The per-remote exact-tip fetch notices a rewrite instead of silently
    adopting it: the publish fails before the push and the replacement tip stays."""
    repo = make_repo(tmp_path)
    remote = tmp_path / "remote.git"
    must(tmp_path, "init", "-q", "--bare", str(remote))
    monkeypatch.setattr(collective, "REPO_ROOT", repo)
    install = "personal-laptop"
    ref = collective._remote_ref(install)
    base = status_commit(repo, remote_status_doc(install, "base"))
    must(repo, "update-ref", ref, base, "")
    must(repo, "push", "-q", str(remote), f"{base}:{ref}")
    git = SimpleNamespace(run=live_git)
    tip, problem = collective_publish._remote_tip(repo, str(remote), ref, git)
    assert tip == base and problem == ""               # the last-known tip is now tracked
    replacement = status_commit(repo, remote_status_doc(install, "replacement"))
    # Test setup intentionally rewrites the remote with an independent root commit;
    # the production push seam is still asserted never to use force below.
    must(repo, "push", "-q", "--force", str(remote), f"{replacement}:{ref}")
    pushes = []

    def push(repo_, url, refspec, gh_user=None):
        pushes.append((url, refspec))
        return True, ""

    st = publish_settings(tmp_path, [str(remote)])
    out = collective.publish_if_changed(st, NOW, live_seams(Notes(), push=push))

    assert out["published"] and out["pushed"] == [] and out["failed"] == [str(remote)]
    assert pushes == []
    assert must(remote, "rev-parse", ref) == replacement
    log = (st.state_dir / "agentflow.log").read_text(encoding="utf-8")
    assert "not a fast-forward" in log


def test_a_rewrite_after_a_successful_push_is_detected(tmp_path, monkeypatch):
    """The just-pushed tip is the rewrite baseline too. Otherwise a rewrite to a
    descendant of the pre-push remote tip would slip through as a fast-forward."""
    repo = make_repo(tmp_path)
    remote = tmp_path / "remote.git"
    must(tmp_path, "init", "-q", "--bare", str(remote))
    monkeypatch.setattr(collective, "REPO_ROOT", repo)
    st = publish_settings(tmp_path, [str(remote)])
    install = "personal-laptop"
    ref = collective._remote_ref(install)
    calls = []

    def push(repo_, url, refspec, gh_user=None):
        calls.append(refspec)
        return pushing.push(repo_, url, refspec, gh_user)

    sm = live_seams(Notes(), push=push, task_state=lambda name: "Ready")
    first = collective.publish_if_changed(st, NOW, sm)
    assert first["published"] and first["pushed"] == [str(remote)] and len(calls) == 1
    pushed_tip = must(repo, "rev-parse", ref)
    tracking = collective_publish._tracking_ref(str(remote), ref)
    assert must(repo, "rev-parse", tracking) == pushed_tip
    replacement = status_commit(repo, remote_status_doc(install, "replacement"))
    must(repo, "push", "-q", "--force", str(remote), f"{replacement}:{ref}")

    second = collective.publish_if_changed(st, NOW + timedelta(minutes=61), sm)

    assert second["published"] and second["pushed"] == []
    assert second["failed"] == [str(remote)]
    assert len(calls) == 1                              # detection happened before a retry push
    assert must(remote, "rev-parse", ref) == replacement


def test_foreign_or_install_less_remote_status_documents_are_refused(tmp_path, monkeypatch):
    """A misconfigured remote is never 'integrated' into this install's lineage:
    foreign and ambiguous documents both fail loudly before any push is attempted."""
    repo = make_repo(tmp_path)
    foreign_remote = tmp_path / "foreign.git"
    missing_remote = tmp_path / "missing-install.git"
    invalid_remote = tmp_path / "invalid.git"
    remotes = (foreign_remote, missing_remote, invalid_remote)
    for remote in remotes:
        must(tmp_path, "init", "-q", "--bare", str(remote))
    monkeypatch.setattr(collective, "REPO_ROOT", repo)
    install = "personal-laptop"
    ref = collective._remote_ref(install)
    foreign = status_commit(repo, remote_status_doc("other-install", "x"))
    missing = status_commit(repo, {"label": "Test Install", "updated_at": "x"})
    invalid = status_commit(repo, {"install": install, "updated_at": "x"})  # no label
    for remote, tip in zip(remotes, (foreign, missing, invalid)):
        must(repo, "push", "-q", str(remote), f"{tip}:{ref}")
    pushes = []

    def push(repo_, url, refspec, gh_user=None):
        pushes.append((url, refspec))
        return True, ""

    st = publish_settings(tmp_path, [str(remote) for remote in remotes])
    out = collective.publish_if_changed(st, NOW, live_seams(Notes(), push=push))

    assert out["published"] and out["pushed"] == []
    assert out["failed"] == [str(remote) for remote in remotes]
    assert pushes == []                                  # validation failed before the push
    for remote, tip in zip(remotes, (foreign, missing, invalid)):
        assert must(remote, "rev-parse", ref) == tip
    log = (st.state_dir / "agentflow.log").read_text(encoding="utf-8")
    assert "belongs to other-install" in log and "<missing install>" in log
    assert "label" in log and "status invalid" in log


def test_build_takes_an_aware_now_like_the_oversight_tools_pass(tmp_path):
    """swarm_status (the Desktop oversight tool) passes datetime.now().astimezone(); the log's
    stamps are naive local - comparing the two raised 'can't compare offset-naive and
    offset-aware datetimes' (laptop, 2026-09-24)."""
    st = s(tmp_path)
    st.log_file.parent.mkdir(parents=True, exist_ok=True)
    stamp = (NOW - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
    st.log_file.write_text(f"{stamp} tick failed: boom\n", encoding="utf-8")
    aware = NOW.astimezone()                          # the same instant, with the local offset
    doc = collective.build(st, aware, seams())
    assert doc["last_error"].endswith("tick failed: boom")
    assert doc == collective.build(st, NOW, seams())  # the same document as a naive now


def test_swarm_status_reads_the_real_build_without_a_timezone_error(tmp_path):
    from agentflow_loop import oversight
    st = s(tmp_path)
    st.log_file.parent.mkdir(parents=True, exist_ok=True)
    st.log_file.write_text("2026-09-21 11:55:00 levels flow failed: x\n", encoding="utf-8")
    got = oversight.swarm_status(st, build=lambda settings, now: collective.build(settings, now, seams()),
                                 peers_cached=lambda settings, now: [], now=NOW.astimezone())
    assert got["self"]["last_error"].endswith("levels flow failed: x")


def test_publish_refuses_an_invalid_build_loudly(tmp_path, monkeypatch):
    """Writes strict (boundary spec rule 5): a document that fails the schema is a
    bug in build() - it is logged and never committed, and the result names why."""
    repo = make_repo(tmp_path)
    monkeypatch.setattr(collective, "REPO_ROOT", repo)
    st = publish_settings(tmp_path, [])
    real = collective.build

    def broken(settings, now=None, seams=None):
        doc = real(settings, now, seams)
        doc.pop("install")
        return doc

    monkeypatch.setattr(collective, "build", broken)
    out = collective.publish_if_changed(st, NOW, live_seams(Notes()))
    assert out == {"published": False, "pushed": [],
                   "failed": ["schema: install: Field required"]}
    log = st.log_file.read_text(encoding="utf-8")
    assert "status document invalid" in log


# --- the install-knob config block (Install_Config_Consistency) -----------------


def test_build_carries_the_config_block_a_peer_can_read(tmp_path):
    """`config` = {matrix_version, knobs} - effective values/digests only - and
    the document still validates, with the block visible to a read_status caller."""
    from agentflow_loop import status_schema
    st = s(tmp_path)
    st.state_dir.mkdir(parents=True)
    doc = collective.build(st, NOW, seams())
    conf = doc["config"]
    assert conf["matrix_version"]
    # an unset knob publishes its effective default, not "absent"
    assert conf["knobs"]["verify.recipes.AgentFlow.timeout_s"] == 1800
    assert status_schema.validate_status(doc) == ""
    got, err = status_schema.read_status(doc)
    assert err == "" and got["config"] == conf


def test_a_knob_edit_moves_the_fingerprint(tmp_path):
    """config is NOT fingerprint-excluded like capacity: a knob change must
    republish the document, exactly like head/queue drift does."""
    st = s(tmp_path)
    st.state_dir.mkdir(parents=True)
    before = collective._fingerprint(collective.build(st, NOW, seams()))
    st.verify = {"recipes": {"AgentFlow": {"timeout_s": 5400}}}
    after = collective._fingerprint(collective.build(st, NOW, seams()))
    assert before != after


def test_an_unbuildable_config_block_degrades_to_none(tmp_path, monkeypatch):
    """A resolver failure must not take the publish down - _config_doc's posture
    is _focus_doc's: the block is None, the rest of the document stands."""
    from agentflow_loop import config_matrix, status_schema
    monkeypatch.setattr(config_matrix, "build_block",
                        lambda settings: (_ for _ in ()).throw(RuntimeError("boom")))
    st = s(tmp_path)
    st.state_dir.mkdir(parents=True)
    doc = collective.build(st, NOW, seams())
    assert doc["config"] is None and status_schema.validate_status(doc) == ""


# --- peer_entry / peer_statuses: the structured reachability errors ------------
#
# swarm_status and doctor's peer rows both read these entries: `error` names the
# failed leg (never a bare "not reachable"), `detail` is its one-line fix text,
# `last_seen` the newest updated_at any leg saw, `tried` the transports that ran
# - fast path first, then the git status ref.

PEER = {"install": "tower-b", "repo": "Org/AgentFlow", "ref": "status/tower-b",
        "gh_user": "u", "fastpath_url": "http://100.64.10.2:8788"}
PEER_TOKEN = lambda spec, conf: ("tok", "")


def _down(*a, **k):
    raise OSError("timed out")


def test_peer_entry_fastpath_document_needs_no_git_leg():
    doc = {"install": "tower-b", "updated_at": NOW.isoformat()}
    entry = collective.peer_entry(PEER, {}, NOW,
                                  request=lambda *a, **k: (200, doc),
                                  peer_token=PEER_TOKEN,
                                  git_fetch=lambda spec: 1 / 0)
    assert entry["error"] == "" and entry["doc"] == doc
    assert entry["tried"] == ["fastpath"] and entry["last_seen"] == NOW.isoformat()


def test_peer_entry_fastpath_timeout_with_a_fresh_git_doc():
    """The 2026-09-28 cleanroom record: the peer publishes on schedule while its
    :8788 answers nothing - 'the peer is up but the status fetch fails',
    not 'the peer is dark'."""
    doc = {"install": "tower-b", "updated_at": NOW.isoformat()}
    entry = collective.peer_entry(PEER, {}, NOW, request=_down, peer_token=PEER_TOKEN,
                                  git_fetch=lambda spec: doc)
    assert entry["error"] == "fastpath_timeout"
    assert entry["doc"] == doc and entry["tried"] == ["fastpath", "git"]
    assert entry["detail"] == collective.PEER_ERROR_HINTS["fastpath_timeout"]
    assert entry["last_seen"] == NOW.isoformat()


def test_peer_entry_no_document_on_either_leg_is_no_status_published():
    entry = collective.peer_entry(PEER, {}, NOW, request=_down, peer_token=PEER_TOKEN,
                                  git_fetch=lambda spec: None)
    assert entry["error"] == "no_status_published" and entry["doc"] is None
    assert "install-task collective" in entry["detail"]
    assert entry["tried"] == ["fastpath", "git"] and entry["last_seen"] is None


def test_peer_entry_answered_without_a_document_is_no_status_published():
    """The peer's :8788 answered but carried no status document, and no git
    status ref exists either - nothing is being published."""
    entry = collective.peer_entry(PEER, {}, NOW,
                                  request=lambda *a, **k: (503, {}),
                                  peer_token=PEER_TOKEN,
                                  git_fetch=lambda spec: None)
    assert entry["error"] == "no_status_published"


def test_peer_entry_an_old_document_is_status_stale():
    old = (NOW - timedelta(hours=4)).isoformat()      # > 3 beats at the 60-min default
    doc = {"install": "tower-b", "updated_at": old}
    entry = collective.peer_entry(PEER, {}, NOW, request=_down, peer_token=PEER_TOKEN,
                                  git_fetch=lambda spec: doc)
    assert entry["error"] == "status_stale" and entry["doc"] == doc
    assert entry["last_seen"] == old


def test_peer_statuses_keeps_last_seen_from_the_peers_cache(tmp_path):
    """Both legs down, but peers.cached fetched a fresh document earlier - the
    entry still says when this peer was last seen, and the error is the fast
    path's (a recently-published peer is up; the status fetch is not)."""
    recent = (NOW - timedelta(minutes=30)).isoformat()
    st = s(tmp_path, collective={"peers": [PEER]})
    st.state_dir.mkdir(parents=True)
    (st.state_dir / "peers.json").write_text(json.dumps({"entries": [
        {"install": "tower-b", "doc": {"updated_at": recent},
         "error": "", "fetched_at": "x"}]}), encoding="utf-8")
    [entry] = collective.peer_statuses(st, NOW, request=_down, peer_token=PEER_TOKEN,
                                       git_fetch=lambda spec: None)
    assert entry["error"] == "fastpath_timeout"
    assert entry["doc"] == {"updated_at": recent}
    assert entry["last_seen"] == recent


def test_peer_statuses_pass_the_resolved_proxy_to_the_default_request(tmp_path, monkeypatch):
    """Doctor hands the resolved [mailbox] proxy down and the default fastpath
    leg calls relay.request with it (peer tailnet URLs are unreachable direct
    on a userspace install). An injected `request` seam keeps its
    (url, token, timeout=...) signature - it never sees the kwarg."""
    from directive_queue_mcp import relay
    calls = []
    monkeypatch.setattr(relay, "request",
                        lambda url, token, **kw: calls.append(kw)
                        or (200, {"updated_at": NOW.isoformat()}))
    st = s(tmp_path, collective={"peers": [
        {"install": "tower-b", "fastpath_url": "http://100.64.10.2:8788"}]})
    st.state_dir.mkdir(parents=True, exist_ok=True)
    collective.peer_statuses(st, NOW, peer_token=PEER_TOKEN,
                             proxy="http://localhost:1056")
    assert calls == [{"proxy": "http://localhost:1056", "timeout": relay.PROBE_TIMEOUT_S}]

    def request(*a, **k):
        calls.append(k)
        raise OSError("down")

    calls.clear()
    collective.peer_statuses(st, NOW, request=request, peer_token=PEER_TOKEN,
                             proxy="http://localhost:1056")
    assert calls == [{"timeout": relay.PROBE_TIMEOUT_S}]   # the seam's signature held


# --- pulse-mode probe backoff (Pulse_Level_Hard_Stop 2.1) ---------------------
#
# pulse=True turns on state_dir/peer_health.json: a peer whose last probe timed
# out is not re-probed inside its [collective] peer_backoff_s window - the row
# reports the standing "unreachable since" note and no remote leg runs at all.
# FP_ONLY has no repo/ref, so the fastpath probe is its only remote leg.

FP_ONLY = {"install": "tower-b", "fastpath_url": "http://100.64.10.2:8788"}


def test_pulse_peer_statuses_back_off_after_a_failed_probe(tmp_path):
    calls = []

    def request(*a, **k):
        calls.append(1)
        raise OSError("timed out")

    st = s(tmp_path, collective={"peers": [FP_ONLY]})
    st.state_dir.mkdir(parents=True, exist_ok=True)
    [first] = collective.peer_statuses(st, NOW, request=request,
                                       peer_token=PEER_TOKEN, pulse=True)
    assert first["error"] == "fastpath_timeout" and calls == [1]
    [second] = collective.peer_statuses(st, NOW + timedelta(seconds=60),
                                        request=request, peer_token=PEER_TOKEN,
                                        pulse=True)
    assert calls == [1]                                  # no second probe
    assert second["error"] == "backoff" and second["tried"] == ["backoff"]
    assert "unreachable since" in second["detail"]
    assert "next probe" in second["detail"]


def test_hand_run_peer_statuses_ignore_the_backoff(tmp_path):
    """pulse=False - swarm_status, the hand-run doctor, the doctor MCP tool -
    always probes for real; the backoff file is a pulse economy, never a
    blindfold for a human who asked."""
    calls = []

    def request(*a, **k):
        calls.append(1)
        raise OSError("timed out")

    st = s(tmp_path, collective={"peers": [FP_ONLY]})
    st.state_dir.mkdir(parents=True, exist_ok=True)
    collective.peer_statuses(st, NOW, request=request, peer_token=PEER_TOKEN,
                             pulse=True)
    [entry] = collective.peer_statuses(st, NOW + timedelta(seconds=5),
                                       request=request, peer_token=PEER_TOKEN)
    assert len(calls) == 2 and entry["error"] == "fastpath_timeout"


def test_a_probe_that_answers_resets_the_backoff(tmp_path):
    doc = {"install": "tower-b", "updated_at": NOW.isoformat()}
    calls = []

    def up(*a, **k):
        calls.append(1)
        return 200, doc

    st = s(tmp_path, collective={"peers": [FP_ONLY]})
    st.state_dir.mkdir(parents=True, exist_ok=True)
    collective.peer_statuses(st, NOW, request=_down, peer_token=PEER_TOKEN,
                             pulse=True)
    window = NOW + timedelta(seconds=600)                # the default window opens
    [entry] = collective.peer_statuses(st, window, request=up,
                                       peer_token=PEER_TOKEN, pulse=True)
    assert calls == [1] and entry["error"] == ""
    # ...and the streak reset: the very next beat probes again as usual
    collective.peer_statuses(st, window + timedelta(seconds=1), request=up,
                             peer_token=PEER_TOKEN, pulse=True)
    assert len(calls) == 2
# --- the resources block (Agent_Resource_Tracking item 4) -----------------------
#
# Advisory like capacity: live samples drift on every reading, so the block
# rides the document but stays out of the fingerprint - a sample landing must
# never itself decide a republish.


def _seed_run(sd, pid, kind="devin", peak_mb=2000.0):
    sd.mkdir(parents=True, exist_ok=True)
    path = sd / "resource-runs.jsonl"
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(
            {"at": "2026-09-21T11:00:00", "agent_kind": kind, "repo": "R",
             "file": "d.md", "pid": pid, "peak_mb": peak_mb,
             "peak_cpu": 30.0, "exit": 0}) + "\n")


def test_build_publishes_the_resources_block(tmp_path):
    from agentflow_loop import status_schema
    st = s(tmp_path)
    for pid in range(6):                                    # past the sample floor
        _seed_run(st.state_dir, pid)
    doc = collective.build(st, NOW, seams())
    res = doc["resources"]
    assert res["typical"]["devin"]["source"] == "measured"
    assert res["typical"]["devin"]["n"] == 6
    assert res["typical"]["devin"]["peak_mb"] == 2000.0
    assert res["agents"] == {}                              # nothing live mid-sample
    assert status_schema.validate_status(doc) == ""


def test_the_resources_block_is_empty_not_absent_on_a_fresh_install(tmp_path):
    doc = collective.build(s(tmp_path), NOW, seams())
    assert doc["resources"] == {"agents": {}, "typical": {}}


def test_a_new_sample_does_not_move_the_fingerprint(tmp_path):
    st = s(tmp_path)
    st.state_dir.mkdir(parents=True)
    before = collective._fingerprint(collective.build(st, NOW, seams()))
    _seed_run(st.state_dir, 9)                              # telemetry drifted
    after = collective._fingerprint(collective.build(st, NOW, seams()))
    assert before == after                                  # advisory, like capacity


def test_pending_counts_do_not_move_the_fingerprint():
    """Queue_Pickup WP4 review: a Queued row added or moved must not push a
    commit to the shared status branch - pending rides the heartbeat."""
    doc = {"install": "x", "pending": {"AgentFlow": {"Queued": 1}}}
    moved = {**doc, "pending": {"AgentFlow": {"Queued": 2}, "other repos": {"Approved": 1}}}
    assert collective._fingerprint(doc) == collective._fingerprint(moved)
    assert collective._fingerprint(doc) != collective._fingerprint({**doc, "install": "y"})


def test_an_unbuildable_resources_block_degrades_to_none(tmp_path, monkeypatch):
    from agentflow_loop import resource_sampler, status_schema
    monkeypatch.setattr(resource_sampler, "publish_block",
                        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    st = s(tmp_path)
    st.state_dir.mkdir(parents=True)
    doc = collective.build(st, NOW, seams())
    assert doc["resources"] is None and status_schema.validate_status(doc) == ""



# --- _gh_token: through hard_stop.run_process (Hard_Stop_Followups 2) ----------


class _HungGh:
    instances = []

    def __init__(self, argv, **kw):
        self.argv, self.kw = argv, kw
        self.pid, self.started, self.returncode = 6160, 700.0, None
        type(self).instances.append(self)

    def communicate(self, input=None, timeout=None):
        raise subprocess.TimeoutExpired(self.argv, timeout)

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.returncode = -9
        return self.returncode

    def kill(self):
        self.returncode = -9


def test_a_hung_gh_auth_token_is_tree_killed_and_reported(monkeypatch):
    """`gh auth token` runs through hard_stop.run_process: its expiry kills the gh
    tree instead of leaving it running, and the seam keeps its error shape."""
    from agentflow_loop import hard_stop
    _HungGh.instances = []
    kills = []
    monkeypatch.setattr(hard_stop.subprocess, "Popen", _HungGh)
    monkeypatch.setattr(hard_stop, "_pid_alive",
                        lambda pid, started=None: pid == 6160 and started == 700.0)
    monkeypatch.setattr(hard_stop, "_kill_tree", kills.append)
    token, err = collective_publish._gh_token("u")
    assert token == "" and err.startswith("gh auth token -u u: ")
    assert kills == [6160]
    proc = _HungGh.instances[0]
    assert proc.argv == ["gh", "auth", "token", "-u", "u"]
    assert proc.kw["stdin"] is subprocess.DEVNULL
    assert proc.kw["text"] is True
    assert proc.kw["env"] is not None


def test_gh_auth_token_output_shape_is_unchanged(monkeypatch):
    from agentflow_loop import hard_stop
    calls = []

    def fake(argv, **kw):
        calls.append((argv, kw))
        if len(calls) == 1:
            return subprocess.CompletedProcess(argv, 0, "  tok-123\n", "")
        return subprocess.CompletedProcess(argv, 1, "", "not logged in")
    monkeypatch.setattr(hard_stop, "run_process", fake)
    assert collective_publish._gh_token("a") == ("tok-123", "")
    assert collective_publish._gh_token("b") == ("", "gh auth token -u b: not logged in")
    assert calls[0][1]["timeout_s"] == 30 and calls[0][1]["text"] is True


def test_git_env_bounds_ssh_but_never_over_the_users_own(tmp_path, monkeypatch):
    """PR #1069 review: the bound must not overwrite a user's GIT_SSH_COMMAND,
    ambient or carried in env_extra."""
    from agentflow_loop import hard_stop, repo_env
    seen = []
    monkeypatch.setattr(hard_stop, "run_process",
                        lambda argv, **kw: seen.append(kw["env"])
                        or subprocess.CompletedProcess(argv, 0, b"", b""))
    monkeypatch.setattr(repo_env, "_config_ssh", lambda repo, env: False)
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    monkeypatch.delenv("GIT_SSH", raising=False)
    collective._git_env(tmp_path, "push", "origin", "x")
    assert seen[-1]["GIT_SSH_COMMAND"] == repo_env.BOUNDED_SSH
    collective._git_env(tmp_path, "push", "origin", "x",
                        env_extra={"GIT_SSH_COMMAND": "ssh -i extra"})
    assert seen[-1]["GIT_SSH_COMMAND"] == "ssh -i extra"
    monkeypatch.setenv("GIT_SSH_COMMAND", "ssh -i ~/.ssh/mine")
    collective._git(tmp_path, "fetch", "origin")
    assert seen[-1]["GIT_SSH_COMMAND"] == "ssh -i ~/.ssh/mine"
