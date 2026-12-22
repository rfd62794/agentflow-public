import json
import os
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import inbox, pulse_steps, state as st, tick, tick_watchdog
from agentflow_loop.accounts import AccountCheck
from agentflow_loop.config import Limits

NOW = datetime(2026, 9, 21, 10, 0)


def settings(tmp_path):
    from agentflow_loop.config import Limits
    sd = tmp_path / "state"
    return SimpleNamespace(
        name="t", workspace=tmp_path / "ws", state_dir=sd, protected=frozenset({"ProtectedLists"}),
        limits=Limits(max_concurrent_agents=1, max_wakes_per_day=2, min_free_ram_gb=4),
        memory_triage=False, approvers=("robert",),
        inbox=sd / "inbox", processing=sd / "processing", done=sd / "done", outbox=sd / "outbox",
        state_file=sd / "state.json", lock_file=sd / "tick.lock", log_file=sd / "agentflow.log",
        reviews=sd / "reviews", digest=sd / "digest.md", backlog_policy=sd / "backlog_policy.yaml",
        backlog_state=sd / "backlog.json", decisions_file=sd / "decisions.json",
        decisions_sent=sd / "decisions.sent", alive_file=sd / "resident.alive", claude_cli="claude",
        # Without this, priority_maintenance.sweep falls back to the install's
        # real dispatch-log dir and a live death_events.jsonl leaks a
        # "priority: no set_priority seam" error into queue_maintenance's out.
        dispatch_logs=sd / "dispatch_logs")


class Notes:
    def __init__(self):
        self.lines = []
    def notify(self, text, *, urgent=False):
        self.lines.append(text)
        return "sent"


def d(repo, name, label, branch="b", assigned="devin"):
    # The attributes detect/decisions/queue_maintenance read from scanner.DirectiveInfo.
    return SimpleNamespace(repo=repo, path=Path(f"C:/ws/{repo}/docs/directives/{name}"), queue_label=label,
                           explicit_status=label, has_queue_block=True, branch=branch, base_branch="main",
                           title=name, last_modified=NOW.timestamp(), assigned_to=assigned)


def fake_deps(directives, calls):
    return SimpleNamespace(
        directives=lambda: directives, last_runs=lambda: {}, pid_alive=lambda pid, s=None: False,
        head=lambda repo_root, branch: "abc123",
        run_headless=lambda trig: (calls.append(trig) or ({"summary": "ok"}, "raw")),
        set_status=lambda *a, **k: {}, redispatch=lambda repo, file: calls.append(("redispatch", repo, file)) or {},
        approve=lambda repo, file: {}, diagnose_run=lambda repo, file, path: None)


OK = lambda s, **k: [AccountCheck(True, "claude", ""), AccountCheck(True, "devin", "")]


def test_account_mismatch_stops_the_tick_and_says_why(tmp_path):
    s, notes, calls = settings(tmp_path), Notes(), []
    bad = lambda s, **k: [AccountCheck(False, "claude", "account mismatch: expected A, got B")]
    out = tick.run(s, NOW, deps=fake_deps([d("R", "X.md", "Review")], calls), notifier=notes,
                   check_accounts=bad, check_ram=lambda s: (True, ""))
    assert out["skipped"].startswith("account")
    assert calls == [] and "expected A, got B" in notes.lines[0]


def test_low_ram_skips(tmp_path):
    s, notes, calls = settings(tmp_path), Notes(), []
    out = tick.run(s, NOW, deps=fake_deps([], calls), notifier=notes, check_accounts=OK,
                   check_ram=lambda s: (False, "only 2.0 GB free RAM (floor 4.0 GB); tick skipped"))
    assert "RAM" in out["skipped"] and calls == []


def test_sustained_cpu_skips_the_tick(tmp_path):
    # The composite gate behind the check_ram seam: a sustained over-ceiling reading skips.
    from agentflow_loop import resources
    s, notes, calls = settings(tmp_path), Notes(), []
    s.limits = Limits(max_concurrent_agents=1, max_wakes_per_day=2, min_free_ram_gb=4,
                      max_cpu_pct=80, cpu_sample_seconds=60)
    store = {"sample": {"pct": 90.0, "at": (NOW - timedelta(seconds=90)).isoformat(timespec="seconds"),
                        "over_since": (NOW - timedelta(seconds=90)).isoformat(timespec="seconds")}}
    seams = SimpleNamespace(free_ram=lambda: 8.0, cpu_pct=lambda: 95.0, on_battery=lambda: False,
                            load_cpu=lambda path: dict(store["sample"]),
                            save_cpu=lambda path, sample: store.__setitem__("sample", dict(sample)))
    out = tick.run(s, NOW, deps=fake_deps([], calls), notifier=notes, check_accounts=OK,
                   check_ram=lambda s_: resources.resources_ok(s_, NOW, seams))
    assert "CPU" in out["skipped"] and calls == []


def test_the_default_gate_is_resources_ok(tmp_path, monkeypatch):
    # No check_ram passed: the tick must call resources.resources_ok on its own clock.
    from agentflow_loop import resources
    s, calls = settings(tmp_path), []
    seen = {}
    monkeypatch.setattr(resources, "resources_ok",
                        lambda s_, now, seams=None: seen.update(now=now) or (True, ""))
    tick.run(s, NOW, deps=fake_deps([], calls), notifier=Notes(), check_accounts=OK)
    assert seen["now"] == NOW


def test_protected_repos_never_become_triggers(tmp_path):
    s, notes, calls = settings(tmp_path), Notes(), []
    ds = [d("ProtectedLists", "A.md", "Review"), d("Other", "B.md", "Review")]
    tick.run(s, NOW, deps=fake_deps(ds, calls), notifier=notes, check_accounts=OK, check_ram=lambda s: (True, ""))
    repos = {t.get("repo") for t in calls if isinstance(t, dict)}
    assert "ProtectedLists" not in repos and "Other" in repos


def test_approved_is_not_redispatched_while_an_agent_runs(tmp_path):
    s, notes, calls = settings(tmp_path), Notes(), []
    ds = [d("R", "Running.md", "In progress"), d("R", "Next.md", "Approved")]
    deps = fake_deps(ds, calls)
    deps.last_runs = lambda: {("r", "running.md"): {"pid": 1, "proc_started": 100.0}}
    deps.pid_alive = lambda pid, s=None: True
    tick.run(s, NOW, deps=deps, notifier=notes, check_accounts=OK, check_ram=lambda s: (True, ""))
    assert not any(c[0] == "redispatch" for c in calls if isinstance(c, tuple))


def test_wake_cap_is_reported_once(tmp_path):
    s, notes, calls = settings(tmp_path), Notes(), []
    ds = [d("R", f"D{i}.md", "Review", branch=f"b{i}") for i in range(5)]
    tick.run(s, NOW, deps=fake_deps(ds, calls), notifier=notes, check_accounts=OK, check_ram=lambda s: (True, ""))
    assert sum("cap" in line for line in notes.lines) == 1


def test_overlapping_tick_exits_quietly(tmp_path):
    s = settings(tmp_path)
    s.state_dir.mkdir(parents=True)
    from agentflow_loop import state as st
    assert st.acquire_lock(s.lock_file)
    out = tick.run(s, NOW, deps=fake_deps([], []), notifier=Notes(), check_accounts=OK, check_ram=lambda s: (True, ""))
    assert out == {"skipped": "another tick is running"}


class _FakeTimer:
    """threading.Timer's seam for the watchdog wiring tests: records
    (interval, fn) and never fires - the tests only check it was cancelled."""
    def __init__(self, interval, fn, made):
        self.interval, self.fn = interval, fn
        self.daemon = False
        self.cancelled = False
        made.append(self)

    def start(self):
        pass

    def cancel(self):
        self.cancelled = True


def _watchdog_spy(monkeypatch):
    """Real Watchdogs with recorded fake timers; returns the timer list."""
    timers = []
    real = tick_watchdog.Watchdog

    def make(settings_, **kw):
        return real(settings_,
                    timer_factory=lambda i, f: _FakeTimer(i, f, timers),
                    log=lambda line: None, **kw)

    monkeypatch.setattr(tick_watchdog, "Watchdog", make)
    return timers


def test_the_watchdog_timer_is_cancelled_when_the_tick_returns(tmp_path, monkeypatch):
    """tick.run wraps its locked body in the hang watchdog: a normal return
    runs stop() - timer cancelled, active watchdog cleared, lock released."""
    timers = _watchdog_spy(monkeypatch)
    s, calls = settings(tmp_path), []
    try:
        out = tick.run(s, NOW, deps=fake_deps([], calls), notifier=Notes(),
                       check_accounts=OK, check_ram=lambda s: (True, ""))
        assert out.get("written") == 0
        assert timers and timers[0].cancelled
        assert tick_watchdog._active is None
        assert not s.lock_file.exists()
        assert not tick_watchdog.heartbeat_path(s.state_dir).exists()
    finally:
        tick_watchdog._active = None


def test_the_watchdog_timer_is_cancelled_when_the_tick_raises(tmp_path, monkeypatch):
    """The same on the exception path: a raise inside the locked body still
    stops the watchdog and frees the lock."""
    timers = _watchdog_spy(monkeypatch)
    s, calls = settings(tmp_path), []

    def boom(s_, **k):
        raise RuntimeError("account check blew up")

    try:
        with pytest.raises(RuntimeError, match="blew up"):
            tick.run(s, NOW, deps=fake_deps([], calls), notifier=Notes(),
                     check_accounts=boom, check_ram=lambda s: (True, ""))
        assert timers and timers[0].cancelled
        assert tick_watchdog._active is None
        assert not s.lock_file.exists()
    finally:
        tick_watchdog._active = None


def test_each_step_boundary_lands_in_the_heartbeat(tmp_path, monkeypatch):
    """run_step is the tick's step boundary: every named step notes itself in
    tick.heartbeat.json so a hang report can say WHERE, not just THAT - a step
    that never returns leaves its own name, never a stale one or 'tick start'."""
    _watchdog_spy(monkeypatch)
    s, calls = settings(tmp_path), []
    seen = {}

    def spy(*a, **k):
        seen["beat"] = dict(tick_watchdog.read_heartbeat(s.state_dir) or {})

    monkeypatch.setitem(pulse_steps.REGISTRY, "board_pass", spy)
    try:
        tick.run(s, NOW, deps=fake_deps([], calls), notifier=Notes(),
                 check_accounts=OK, check_ram=lambda s: (True, ""))
        assert seen["beat"]["step"] == "board_pass"
        assert seen["beat"]["step_started"] <= seen["beat"]["beat_at"]
        assert seen["beat"]["pid"] == os.getpid()
    finally:
        tick_watchdog._active = None


def test_a_passing_account_check_stamps_accounts_ok(tmp_path):
    s = settings(tmp_path)
    tick.run(s, NOW, deps=fake_deps([], []), notifier=Notes(), check_accounts=OK,
             check_ram=lambda s: (True, ""))
    stamp = (s.state_dir / "accounts-ok").read_text(encoding="utf-8")
    assert datetime.fromisoformat(stamp) == NOW


def test_a_failing_account_check_leaves_no_accounts_ok(tmp_path):
    s = settings(tmp_path)
    bad = lambda s, **k: [AccountCheck(False, "claude", "nope")]
    tick.run(s, NOW, deps=fake_deps([], []), notifier=Notes(), check_accounts=bad,
             check_ram=lambda s: (True, ""))
    assert not (s.state_dir / "accounts-ok").exists()


def test_decide_rejects_unparseable_reply(tmp_path, monkeypatch):
    s = settings(tmp_path)
    assert "not understood" in tick.apply_reply(s, "banana")


def test_backlog_never_scans_a_protected_repo(tmp_path, monkeypatch):
    # backlog.generate walks policy.repos straight from backlog_policy.yaml, not the filtered
    # directives, so a protected repo listed there must be removed before generate sees it.
    from agentflow_loop import backlog
    s = settings(tmp_path)
    s.state_dir.mkdir(parents=True)
    s.backlog_policy.write_text("repos: [ProtectedLists, Other]\nauthorised: []\n", encoding="utf-8")
    seen = {}
    monkeypatch.setattr(backlog, "generate",
                        lambda ws, policy, st, now, **kw: seen.setdefault("repos", policy.repos) and {})
    tick.backlog_pass(s, fake_deps([], []), NOW, {"blocked": []})
    assert seen["repos"] == ("Other",)


def test_decisions_text_lists_what_waits_on_robert(tmp_path):
    s = settings(tmp_path)
    s.state_dir.mkdir(parents=True)
    deps = fake_deps([d("R", "Stuck.md", "Blocked"), d("R", "Busy.md", "In progress")], [])
    text = tick.decisions_text(s, deps=deps)
    assert "Stuck" in text and "Busy" not in text


def test_decisions_text_when_nothing_waits(tmp_path):
    s = settings(tmp_path)
    s.state_dir.mkdir(parents=True)
    assert tick.decisions_text(s, deps=fake_deps([], [])) == "nothing waiting on you"


def _context_sidecar(s, rows):
    from agentflow_loop import context
    (s.state_dir / context.LATEST_FILE).write_text(json.dumps(rows), encoding="utf-8")


def test_decisions_text_lists_sessions_past_the_context_hard_line(tmp_path):
    s = settings(tmp_path)
    s.state_dir.mkdir(parents=True)
    _context_sidecar(s, {"big-proj": {"session": "abcdef1234", "context": 190000},
                         "small": {"session": "s2", "context": 50000}})
    text = tick.decisions_text(s, deps=fake_deps([], []))
    assert "1 session(s) past the context hard line" in text
    assert "- big-proj (abcdef12): ctx 190k / hard 180k" in text
    assert "small" not in text


def test_decisions_text_is_quiet_below_the_hard_line_or_with_no_sidecar(tmp_path):
    s = settings(tmp_path)
    s.state_dir.mkdir(parents=True)
    assert tick.decisions_text(s, deps=fake_deps([], [])) == "nothing waiting on you"
    _context_sidecar(s, {"proj": {"session": "s1", "context": 170000}})
    assert tick.decisions_text(s, deps=fake_deps([], [])) == "nothing waiting on you"


def test_a_failing_over_hard_never_breaks_decisions(tmp_path, monkeypatch):
    from agentflow_loop import context
    s = settings(tmp_path)
    s.state_dir.mkdir(parents=True)
    monkeypatch.setattr(context, "over_hard",
                        lambda settings: (_ for _ in ()).throw(RuntimeError("boom")))
    deps = fake_deps([d("R", "Stuck.md", "Blocked")], [])
    text = tick.decisions_text(s, deps=deps)
    assert "Stuck" in text and "context hard line" not in text


def board_file(tmp_path, focus="Other"):
    p = tmp_path / "projects.yaml"
    p.write_text(f"focus: {focus}\nprojects:\n  - {{name: Other, tier: active, repo: me/Other}}\n"
                 "  - {name: R, tier: active, repo: me/R}\n", encoding="utf-8")
    return p


def test_focus_spends_the_wake_cap_on_the_focused_project_first(tmp_path):
    s, notes, calls = settings(tmp_path), Notes(), []
    s.limits = __import__("agentflow_loop.config", fromlist=["Limits"]).Limits(1, 1, 4)
    s.board_file, s.board_daily_at = board_file(tmp_path), "23:59"
    ds = [d("R", "A.md", "Review", branch="a"), d("Other", "B.md", "Review", branch="b")]
    tick.run(s, NOW, deps=fake_deps(ds, calls), notifier=notes, check_accounts=OK, check_ram=lambda s: (True, ""))
    assert [t["repo"] for t in calls if isinstance(t, dict)] == ["Other"]


def test_without_a_focus_the_order_is_unchanged(tmp_path):
    s, notes, calls = settings(tmp_path), Notes(), []
    s.limits = __import__("agentflow_loop.config", fromlist=["Limits"]).Limits(1, 1, 4)
    s.board_file, s.board_daily_at = board_file(tmp_path).with_name("missing.yaml"), "23:59"
    ds = [d("R", "A.md", "Review", branch="a"), d("Other", "B.md", "Review", branch="b")]
    tick.run(s, NOW, deps=fake_deps(ds, calls), notifier=notes, check_accounts=OK, check_ram=lambda s: (True, ""))
    assert [t["repo"] for t in calls if isinstance(t, dict)] == ["R"]


def test_decide_routes_board_replies_to_the_board(tmp_path):
    s = settings(tmp_path)
    s.state_dir.mkdir(parents=True)
    s.board_file = board_file(tmp_path)
    assert "no such proposal" in tick.apply_reply(s, "yes P7")


def test_decide_records_the_channel_actor(tmp_path):
    s = settings(tmp_path)
    s.state_dir.mkdir(parents=True)
    seen = {}
    service = SimpleNamespace(set_status=lambda *a, **k: (seen.setdefault("actor", k.get("actor")), {})[1],
                              approve=lambda *a, **k: {})
    deps = fake_deps([d("R", "Stuck.md", "Blocked")], [])
    deps.service = service
    tick.apply_reply(s, "drop 1", deps=deps, actor="robert-slack")
    assert seen["actor"] == "robert-slack"


def test_cli_actor_is_install_scoped(tmp_path, monkeypatch):
    """`agentflow decide` stamps the same install-qualified actor the queue's
    current_actor() derives - CLI_ACTOR is computed through config.human_actor."""
    import importlib
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[install]\nname = "tower-b"\n', encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    try:
        importlib.reload(tick)
        assert tick.CLI_ACTOR == "robert-claude-tower"
        cfg.write_text('[install]\nname = "personal-laptop"\n', encoding="utf-8")
        importlib.reload(tick)
        assert tick.CLI_ACTOR == "robert-claude-laptop"
    finally:
        monkeypatch.undo()          # restore the ambient env, then recompute under it
        importlib.reload(tick)


def test_a_tick_between_daily_passes_refreshes_only_the_snapshot(tmp_path):
    s, notes, calls = settings(tmp_path), Notes(), []
    s.board_file, s.board_daily_at = board_file(tmp_path), "23:59"
    before = s.board_file.read_text(encoding="utf-8")
    tick.run(s, NOW, deps=fake_deps([], calls), notifier=notes, check_accounts=OK, check_ram=lambda s: (True, ""))
    assert (s.state_dir / "board-snapshot.json").exists()
    assert s.board_file.read_text(encoding="utf-8") == before
    assert not (tmp_path / "STATUS.md").exists()


def test_the_daily_board_pass_also_refreshes_the_coverage_snapshot(tmp_path, monkeypatch):
    """docs/coverage/latest.{json,md} refreshes on the board pass's once-a-day
    schedule, with no human running `agentflow coverage`."""
    from agentflow_loop import coverage
    s, notes, calls = settings(tmp_path), Notes(), []
    s.board_file, s.board_daily_at = board_file(tmp_path), "00:00"   # due before NOW=10:00
    s.board_out, s.board_title = tmp_path / "board", "t"
    s.board_remotes, s.board_publish_repo = (), None
    seen = {}
    monkeypatch.setattr(coverage, "refresh",
                        lambda st, now=None: seen.setdefault("now", now) or {"changed": False})
    tick.run(s, NOW, deps=fake_deps([], calls), notifier=notes, check_accounts=OK,
             check_ram=lambda s: (True, ""))
    assert seen["now"] == NOW


def test_a_failed_coverage_refresh_does_not_fail_the_board_pass(tmp_path, monkeypatch):
    from agentflow_loop import coverage
    s, notes, calls = settings(tmp_path), Notes(), []
    s.board_file, s.board_daily_at = board_file(tmp_path), "00:00"
    s.board_out, s.board_title = tmp_path / "board", "t"
    s.board_remotes, s.board_publish_repo = (), None
    monkeypatch.setattr(coverage, "refresh",
                        lambda st, now=None: (_ for _ in ()).throw(RuntimeError("boom")))
    out = tick.run(s, NOW, deps=fake_deps([], calls), notifier=notes, check_accounts=OK,
                   check_ram=lambda s: (True, ""))
    assert "error" not in out                                     # the tick still finished
    assert (s.state_dir / "board-day.txt").read_text() == NOW.strftime("%Y-%m-%d")


def test_the_tick_actor_is_one_the_queue_lets_dispatch():
    from agentflow_loop import deps as deps_mod
    from directive_queue_mcp import queue_block
    assert deps_mod.ACTOR in queue_block.DISPATCH_ACTORS


def test_runs_on_another_machine_do_not_fill_this_machines_slots(tmp_path):
    from pathlib import Path
    ds = [d("AgentFlow", "Tower_Run.md", "In progress"), d("AgentFlow", "Local_Run.md", "In progress"),
          d("R", "Dead_Local.md", "In progress")]
    runs = {("agentflow", "local_run.md"): {"pid": 11}, ("r", "dead_local.md"): {"pid": 12}}
    assert tick.running_count(ds) == 3                                   # old callers: unchanged
    assert tick.running_count(ds, runs, lambda rec: rec.get("pid") == 11) == 1


def test_running_count_ignores_a_run_whose_pid_was_recycled(tmp_path):
    """The ghost-5252 shape: the recorded pid is live under a new owner, so the
    run_alive record check says dead - the dispatch slot is free. A record that
    cannot say when its process started cannot hold the slot either."""
    from agentflow_loop.run_alive import run_alive
    ds = [d("R", "Local.md", "In progress")]
    runs = {("r", "local.md"): {"pid": 11, "proc_started": 100.0}}
    dead_pid = lambda rec: run_alive(rec, pid_check=lambda pid, s=None: False)
    assert tick.running_count(ds, runs, dead_pid) == 0
    live_pid = lambda rec: run_alive(rec, pid_check=lambda pid, s=None: True)
    assert tick.running_count(ds, runs, live_pid) == 1
    unverifiable = {("r", "local.md"): {"pid": 11}}                  # no proc_started
    assert tick.running_count(ds, unverifiable, live_pid) == 0


def test_an_approved_directive_is_dispatched_while_only_the_tower_is_busy(tmp_path):
    s, notes, calls = settings(tmp_path), Notes(), []
    ds = [d("AgentFlow", "Tower_Run.md", "In progress"), d("R", "A.md", "Approved")]
    tick.run(s, NOW, deps=fake_deps(ds, calls), notifier=notes, check_accounts=OK, check_ram=lambda s: (True, ""))
    assert ("redispatch", "R", "A.md") in calls


def test_another_directives_fresh_log_does_not_keep_a_dead_run_alive(tmp_path):
    # The old check globbed the log dir by name: any same-repo log could fake liveness.
    import os
    s, calls = settings(tmp_path), []
    logs = tmp_path / "logs"
    logs.mkdir()
    foreign = logs / "R_Other_md_devin_20260921_095959.log"   # same repo, different directive
    foreign.write_text("still going\n", encoding="utf-8")
    os.utime(foreign, (NOW.timestamp(), NOW.timestamp()))
    mine = logs / "R_A_md_devin_20260921_010000.log"
    mine.write_text("gone\n", encoding="utf-8")
    old = NOW.timestamp() - 3600
    os.utime(mine, (old, old))
    deps = fake_deps([d("R", "A.md", "In progress")], calls)
    deps.last_runs = lambda: {("r", "a.md"): {"pid": 1, "log": str(mine), "started": "s"}}
    deps.pid_alive = lambda pid: False
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert out["blocked"] == ["R/A.md"] and out["errors"] == []


def test_a_dead_run_whose_own_log_is_fresh_is_left_alone(tmp_path):
    import os
    s, calls = settings(tmp_path), []
    mine = tmp_path / "R_A_md_devin_1.log"
    mine.write_text("alive\n", encoding="utf-8")
    os.utime(mine, (NOW.timestamp(), NOW.timestamp()))
    deps = fake_deps([d("R", "A.md", "In progress")], calls)
    deps.last_runs = lambda: {("r", "a.md"): {"pid": 1, "log": str(mine), "started": "s"}}
    deps.pid_alive = lambda pid: False
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert out["blocked"] == [] and out["errors"] == []


def _cloud_run(tmp_path, final_status=None):
    """A cloud ledger row: pid 0 by design, a provider session id, and a log
    path no local dispatcher ever wrote."""
    return {"pid": 0, "where": "cloud-devin", "provider_session_id": "devin-s1",
            "final_status": final_status, "log": str(tmp_path / "never-written.log"),
            "started": "2026-09-21T08:00:00"}


def test_an_open_cloud_row_survives_the_dead_run_sweep(tmp_path, monkeypatch):
    """The 2026-12-06 false reap: a live cloud row cannot satisfy pid or log
    liveness because both are local-process probes. Its open ledger session is
    the liveness proof, so the sweep writes nothing."""
    _devin_store(tmp_path, monkeypatch)
    s, calls = settings(tmp_path), []
    deps = fake_deps([d("R", "D.md", "In progress")], calls)
    deps.last_runs = lambda: {("r", "d.md"): _cloud_run(tmp_path)}
    deps.pid_alive = lambda pid, s_=None: False
    deps.diagnose_run = lambda *a, **k: pytest.fail("a cloud row has no local death to diagnose")
    deps.set_status = lambda *a, **k: calls.append((a, k)) or {}
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert calls == []
    assert out["blocked"] == [] and out["requeued"] == [] and out["errors"] == []


@pytest.mark.parametrize("final_status", ["expired", "failed", "blocked"])
def test_a_closed_failed_cloud_row_takes_the_block_path(tmp_path, monkeypatch, final_status):
    """Once session_watch's closing row exists, the sweep may reap the queue
    row - through the ordinary Blocked write, never through pid liveness."""
    _devin_store(tmp_path, monkeypatch)
    from directive_queue_mcp import config as queue_config
    monkeypatch.setattr(queue_config, "WORKTREES_ROOT", tmp_path / "wt-root")
    s, seen = settings(tmp_path), {}
    deps = fake_deps([d("R", "D.md", "In progress")], [])
    deps.last_runs = lambda: {("r", "d.md"): _cloud_run(tmp_path, final_status)}
    deps.pid_alive = lambda pid, s_=None: False
    deps.set_status = lambda *a, **k: seen.update(args=a, kw=k) or {}
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert seen["args"] == ("R", "D.md", "Blocked", "In progress")
    assert f"final_status={final_status}" in seen["kw"]["note"]
    assert "devin-s1" in seen["kw"]["note"]
    assert out["blocked"] == ["R/D.md"] and out["surfaced"] == []


def test_a_finished_cloud_row_with_merged_work_surfaces_in_review(tmp_path, monkeypatch):
    """A succeeded/finished closing row takes the existing merged-Review path:
    the merge verdict, not the provider's say-so, is the proof."""
    _devin_store(tmp_path, monkeypatch)
    from directive_queue_mcp import config as queue_config
    monkeypatch.setattr(queue_config, "WORKTREES_ROOT", tmp_path / "wt-root")
    s, seen = settings(tmp_path), {}
    deps = fake_deps([d("R", "D.md", "In progress")], [])
    deps.last_runs = lambda: {("r", "d.md"): _cloud_run(tmp_path, "finished")}
    deps.pid_alive = lambda pid, s_=None: False
    deps.service = SimpleNamespace(
        merge_verdict=lambda repo, file: _verdict("merged", sha="abc123"))
    deps.set_status = lambda *a, **k: seen.update(args=a, kw=k) or {"status": a[2]}
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert seen["args"] == ("R", "D.md", "Review", "In progress")
    assert out["surfaced"] == ["R/D.md"] and out["blocked"] == []


def test_an_approved_row_with_an_open_cloud_session_is_dedup_held_not_reaped(tmp_path):
    """A false reap can land the row back on Approved while the provider
    session still runs. pid 0 is not permission to diagnose it as a dead local
    process; the redispatch reaches the ledger dedup and surfaces its hold."""
    s, calls = settings(tmp_path), []
    deps = fake_deps([d("R", "D.md", "Approved")], calls)
    deps.last_runs = lambda: {("r", "d.md"): _cloud_run(tmp_path)}
    deps.pid_alive = lambda pid, s_=None: False
    deps.diagnose_run = lambda *a, **k: pytest.fail("a cloud row has no local death to diagnose")
    deps.redispatch = lambda *a, **k: {
        "error": "held: already live: devin-s1", "status": "Approved",
        "held": ["already live: devin-s1"]}
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert out["held"] == ["R/D.md"]
    assert out["held_reasons"]["R/D.md"] == ["already live: devin-s1"]
    assert out["blocked"] == [] and out["errors"] == []


def _claimed(name="D.md", branch="directive/r-d"):
    """An In progress row an install Claude claimed interactively: the newest
    queue-log line carries the interactive-claim marker and the claim creates
    no run record by design."""
    item = d("R", name, "In progress", branch=branch)
    item.queue_log = (
        "2026-09-20 09:00 · robert-claude-tower · Queued → In progress — "
        "interactive claim: building it by hand; no dispatch",)
    return item


def test_an_interactively_claimed_row_is_never_dead_run_swept(tmp_path):
    """Interactive_Claim_Edge: a claimed row has no run record at all - the
    old sweep would read that as a dead dispatch and Block it."""
    s, seen = settings(tmp_path), {}
    deps = fake_deps([_claimed()], [])
    deps.set_status = lambda *a, **k: seen.update(args=a) or {}
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert seen == {} and out["blocked"] == [] and out["errors"] == []


def test_a_stale_run_record_does_not_drown_a_claimed_row(tmp_path):
    """An OLD dispatch may have left a runs.jsonl line before the claim; the
    marker on the newest log entry still wins and the tick keeps hands off."""
    s, seen = settings(tmp_path), {}
    deps = fake_deps([_claimed()], [])
    deps.last_runs = lambda: {("r", "d.md"): {"pid": 1}}
    deps.pid_alive = lambda pid: False
    deps.set_status = lambda *a, **k: seen.update(args=a) or {}
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert seen == {} and out["blocked"] == []


def test_a_later_dispatch_entry_retires_the_claim_marker(tmp_path):
    """Only the NEWEST entry counts: a dispatcher's In progress write after
    the claim means the row belongs to the dead-run sweep again."""
    s, seen = settings(tmp_path), {}
    item = _claimed()
    item.queue_log = item.queue_log + (
        "2026-09-21 08:00 · agentflow-tick · Approved → In progress — dispatched",)
    deps = fake_deps([item], [])
    deps.last_runs = lambda: {("r", "d.md"): {"pid": 1}}
    deps.pid_alive = lambda pid: False
    deps.set_status = lambda *a, **k: seen.update(args=a) or {}
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert seen["args"] == ("R", "D.md", "Blocked", "In progress")
    assert out["blocked"] == ["R/D.md"]


def _lost_spawn_writes(deps):
    """Capture the sweep's set_status calls as (args, kwargs) pairs - the
    guard-path sequence shows up as the status verbs in order."""
    seen = []
    deps.set_status = lambda *a, **k: seen.append((a, k)) or {}
    return seen


def test_a_lost_spawn_requeues_a_dead_record_with_a_silent_log(tmp_path, monkeypatch):
    """The directive's synthetic case: an In-progress row whose run record
    holds a dead pid and whose log never grew is requeued as lost-spawn -
    In progress -> Blocked -> Queued -> Approved, the existing guard path -
    with cause=lost-spawn on every note and no diagnose_run call."""
    _devin_store(tmp_path, monkeypatch)
    s = settings(tmp_path)
    deps = fake_deps([d("R", "D.md", "In progress", assigned="claude")], [])
    deps.last_runs = lambda: {("r", "d.md"): {
        "pid": 1, "proc_started": 100.0, "log": None,
        "started": "2026-09-21T09:30:00"}}
    deps.pid_alive = lambda pid, s_=None: False
    deps.diagnose_run = lambda *a, **k: pytest.fail("the death classifier's path must not run")
    seen = _lost_spawn_writes(deps)
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert [a[2] for a, _k in seen] == ["Blocked", "Queued", "Approved"]
    assert all("lost-spawn" in (k.get("note") or "") for _a, k in seen)
    assert out["requeued"] == ["R/D.md"] and out["blocked"] == []


def test_a_lost_spawn_with_no_run_record_requeues(tmp_path, monkeypatch):
    """The #1111 shape: this install's own dispatch claim is past the
    phantom grace, no run record ever wrote and no pending marker is in
    flight - the row requeues as lost-spawn instead of sitting forever."""
    _devin_store(tmp_path, monkeypatch)
    s = settings(tmp_path)
    item = d("R", "D.md", "In progress")
    item.queue_log = (
        "2026-09-21 09:40 · dispatcher · Approved → In progress — "
        "dispatched devin on t in C:/wt/AgentFlow--d",)
    deps = fake_deps([item], [])
    seen = _lost_spawn_writes(deps)
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert [a[2] for a, _k in seen] == ["Blocked", "Queued", "Approved"]
    assert all("lost-spawn" in (k.get("note") or "") for _a, k in seen)
    assert out["requeued"] == ["R/D.md"]


def test_a_lost_spawn_never_touches_a_live_child(tmp_path, monkeypatch):
    """A live recorded pid is a live child - the sweep writes nothing."""
    _devin_store(tmp_path, monkeypatch)
    s = settings(tmp_path)
    deps = fake_deps([d("R", "D.md", "In progress", assigned="claude")], [])
    deps.last_runs = lambda: {("r", "d.md"): {
        "pid": 4321, "proc_started": 100.0, "log": None,
        "started": "2026-09-21T09:30:00"}}
    deps.pid_alive = lambda pid, s_=None: True
    seen = _lost_spawn_writes(deps)
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert seen == [] and out["requeued"] == [] and out["blocked"] == []


def test_a_dead_run_with_log_output_keeps_the_diagnose_path(tmp_path, monkeypatch):
    """The discriminator: output in the log means a child ran - that death
    belongs to diagnose_run and the Blocked note, never the requeue path."""
    _devin_store(tmp_path, monkeypatch)
    s = settings(tmp_path)
    log = tmp_path / "R_D_md_claude_1.log"
    log.write_text("the child worked for a while\n", encoding="utf-8")
    old = NOW.timestamp() - 3600
    os.utime(log, (old, old))
    deps = fake_deps([d("R", "D.md", "In progress", assigned="claude")], [])
    deps.last_runs = lambda: {("r", "d.md"): {
        "pid": 1, "proc_started": 100.0, "log": str(log),
        "started": "2026-09-21T08:00:00"}}
    deps.pid_alive = lambda pid, s_=None: False
    seen = _lost_spawn_writes(deps)
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert [a[2] for a, _k in seen] == ["Blocked"]
    assert out["blocked"] == ["R/D.md"] and out["requeued"] == []


def test_a_fresh_empty_log_is_not_lost_yet(tmp_path, monkeypatch):
    """An empty log inside the 10-minute window is a spawn still writing
    its first bytes - silence alone is the bound, the sweep waits."""
    _devin_store(tmp_path, monkeypatch)
    s = settings(tmp_path)
    log = tmp_path / "R_D_md_claude_2.log"
    log.write_text("", encoding="utf-8")
    os.utime(log, (NOW.timestamp(), NOW.timestamp()))
    deps = fake_deps([d("R", "D.md", "In progress", assigned="claude")], [])
    deps.last_runs = lambda: {("r", "d.md"): {
        "pid": 1, "proc_started": 100.0, "log": str(log),
        "started": "2026-09-21T09:55:00"}}
    deps.pid_alive = lambda pid, s_=None: False
    seen = _lost_spawn_writes(deps)
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert seen == [] and out["requeued"] == []


def test_a_fresh_claim_with_no_record_is_left_alone(tmp_path, monkeypatch):
    """A claim inside the phantom grace may be mid-setup - worktree and
    provision can legally outlive the silence bound - so it is not ours."""
    _devin_store(tmp_path, monkeypatch)
    s = settings(tmp_path)
    item = d("R", "D.md", "In progress")
    item.queue_log = (
        "2026-09-21 09:55 · dispatcher · Approved → In progress — "
        "dispatched devin on t in C:/wt/AgentFlow--d",)
    deps = fake_deps([item], [])
    seen = _lost_spawn_writes(deps)
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert seen == [] and out["requeued"] == []


def test_a_peer_installs_recordless_claim_is_left_alone(tmp_path, monkeypatch):
    """A synced claim naming a sibling install is that install's run - this
    sweep only ever unclaims its own stale dispatch."""
    _devin_store(tmp_path, monkeypatch)
    s = settings(tmp_path)
    item = d("R", "D.md", "In progress")
    item.queue_log = (
        "2026-09-21 09:40 · dispatcher · Approved → In progress — "
        "dispatched devin on personal-laptop in C:/wt/AgentFlow--d",)
    deps = fake_deps([item], [])
    seen = _lost_spawn_writes(deps)
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert seen == [] and out["requeued"] == []


def test_a_refused_lost_spawn_requeue_leaves_the_row_blocked(tmp_path, monkeypatch):
    """The guard decides: on an install that does not delegate the tick the
    Queued write refuses, the row stays Blocked with cause=lost-spawn on it
    and the refusal is reported - nothing is worked around."""
    _devin_store(tmp_path, monkeypatch)
    s = settings(tmp_path)
    deps = fake_deps([d("R", "D.md", "In progress", assigned="claude")], [])
    deps.last_runs = lambda: {("r", "d.md"): {
        "pid": 1, "proc_started": 100.0, "log": None,
        "started": "2026-09-21T09:30:00"}}
    deps.pid_alive = lambda pid, s_=None: False
    seen = []

    def _set_status(*a, **k):
        seen.append(a)
        if a[2] == "Queued":
            return {"error": "requeued already at 09:50 - once per directive per hour"}
        return {}

    deps.set_status = _set_status
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert [a[2] for a in seen] == ["Blocked", "Queued"]
    assert out["blocked"] == ["R/D.md"] and out["requeued"] == []
    assert any("lost-spawn requeue refused" in e for e in out["errors"])


def test_a_trigger_whose_run_failed_is_detected_again(tmp_path):
    # Its key stays in `handled` after a systemic failure (the 2026-09-20 dead API key);
    # the tick drops failed keys so detection can retry it - still spending a wake.
    import json
    from agentflow_loop import inbox
    from agentflow_loop import state as st
    s, notes, calls = settings(tmp_path), Notes(), []
    s.done.mkdir(parents=True)
    dead = inbox.new_trigger("review", NOW, "review:R/X.md@abc123", True, repo="R", file="X.md")
    dead["result"] = {"by": "headless", "outcome": "the agent never answered"}
    (s.done / f"{dead['id']}.json").write_text(json.dumps(dead), encoding="utf-8")
    st.save(st.State(handled={"review:R/X.md@abc123"}, day="2026-09-21"), s.state_file)
    tick.run(s, NOW, deps=fake_deps([d("R", "X.md", "Review")], calls), notifier=notes,
             check_accounts=OK, check_ram=lambda s: (True, ""))
    assert any(isinstance(c, dict) and c.get("key") == "review:R/X.md@abc123" for c in calls)

def _devin_store(tmp_path, monkeypatch):
    """Point the harness's run-record store at a throwaway dir and empty the
    dispatch-log scan, so the devin branches of queue_maintenance never touch
    this machine's real state."""
    from devin_cli_mcp import config as devin_config
    from directive_queue_mcp import config as queue_config
    monkeypatch.setattr(devin_config, "RUNS_DIR", tmp_path / "devin-runs")
    monkeypatch.setattr(devin_config, "LOGS_DIR", tmp_path / "devin-logs")
    monkeypatch.setattr(queue_config, "DISPATCH_LOG_DIR", tmp_path / "dispatch-logs")


def _devin_record(tmp_path, **over):
    from devin_cli_mcp import runs as devin_runs
    fields = dict(
        session_id="s1", repo="R", directive="D.md", worktree=str(tmp_path),
        branch="b", model=None, pid=4321, started="2026-09-21T09:00:00",
        state="running", last_activity="2026-09-21T09:00:00")
    fields.update(over)
    record = devin_runs.RunRecord(**fields)
    devin_runs.save(record)
    return record


def _dead_devin_run(tmp_path, monkeypatch, seen):
    """A devin directive In progress whose recorded pid is dead and whose logs
    are silent — the shape the pid+log check used to Block mid-recovery."""
    _devin_store(tmp_path, monkeypatch)
    deps = fake_deps([d("R", "D.md", "In progress")], [])
    deps.last_runs = lambda: {("r", "d.md"): {"pid": 1}}
    deps.pid_alive = lambda pid: False
    deps.set_status = lambda *a, **k: seen.update(args=a, kw=k) or {}
    return deps


def test_a_devin_run_the_supervisor_owns_survives_a_dead_pid(tmp_path, monkeypatch):
    """A resume relaunch is a new pid nobody recorded, so a dead recorded pid is
    normal mid-recovery. A `running` record whose own pid is live and provably
    its own (start time matches last_activity) is owned, not dead."""
    from directive_queue_mcp import runner
    monkeypatch.setattr(runner, "pid_alive", lambda pid, proc_started=None: True)
    monkeypatch.setattr(runner, "_proc_started",
                        lambda pid: datetime(2026, 9, 21, 9, 0).timestamp())
    s, seen = settings(tmp_path), {}
    deps = _dead_devin_run(tmp_path, monkeypatch, seen)
    _devin_record(tmp_path, state="running")
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert seen == {} and out["blocked"] == []


def test_a_recoverable_devin_record_under_the_cap_is_left_to_the_watcher(tmp_path, monkeypatch):
    """stalled with a resume left is recover.attempt's business, not the tick's."""
    s, seen = settings(tmp_path), {}
    deps = _dead_devin_run(tmp_path, monkeypatch, seen)
    _devin_record(tmp_path, state="stalled", resumes=1)
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert seen == {} and out["blocked"] == []


def test_a_terminal_devin_record_blocks_with_the_records_note(tmp_path, monkeypatch):
    s, seen = settings(tmp_path), {}
    deps = _dead_devin_run(tmp_path, monkeypatch, seen)
    _devin_record(tmp_path, state="failed_verification", note="check exited 1")
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert seen["args"] == ("R", "D.md", "Blocked", "In progress")
    assert seen["kw"]["note"] == "check exited 1; no worktree to checkpoint"
    assert out["blocked"] == ["R/D.md"]


def test_a_live_opencode_run_ignores_an_older_terminal_devin_record(tmp_path, monkeypatch):
    """The opencode lane leaves the row `Assigned to: devin`, so the run record's
    agent - not the assignee - says whose liveness rule applies."""
    from agentflow_loop.pulse_steps import queue_row
    s, seen, reaped = settings(tmp_path), {}, []
    deps = _dead_devin_run(tmp_path, monkeypatch, seen)
    deps.last_runs = lambda: {("r", "d.md"): {"pid": 1, "proc_started": 1.0,
                                            "agent": "opencode"}}
    deps.pid_alive = lambda pid, proc_started=None: True
    monkeypatch.setattr(queue_row, "_reap_dead_tree", lambda *a, **k: reaped.append(a))
    _devin_record(tmp_path, state="failed_verification", note="check exited 1")
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert reaped == [] and seen == {} and out["blocked"] == []


def test_a_recoverable_devin_record_past_the_resume_cap_blocks(tmp_path, monkeypatch):
    s, seen = settings(tmp_path), {}
    deps = _dead_devin_run(tmp_path, monkeypatch, seen)
    _devin_record(tmp_path, state="refused", resumes=2,
                  note="a tool call was rejected: uv pip install x")
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert seen["args"] == ("R", "D.md", "Blocked", "In progress")
    assert "uv pip install x" in seen["kw"]["note"]
    assert out["blocked"] == ["R/D.md"]


def test_a_terminal_devin_record_with_a_lingering_pid_is_reaped_in_the_same_pass(tmp_path, monkeypatch):
    """Small_Fixes_6 (c): the Pulse_Never_Blocks corpse — the refusal verdict
    was terminal but devin.exe's recorded pid stayed alive, so `runs` kept
    counting it and the dispatch slot sat held for ~7 minutes. The Block
    lands AND the tree is terminated in the same pass, through kill.py's own
    teardown (graceful once the close message ends it)."""
    from agentflow_loop import kill as kill_mod
    s, seen, calls = settings(tmp_path), {}, {"terminate": [], "kill": []}
    _devin_store(tmp_path, monkeypatch)
    deps = fake_deps([d("R", "D.md", "In progress")], [])
    deps.last_runs = lambda: {("r", "d.md"): {"pid": 4321, "proc_started": 100.0,
                                             "repo": "R", "file": "D.md"}}
    alive = {"v": True}
    deps.pid_alive = lambda pid, started=None: (
        alive["v"] and pid == 4321
        and (started is None or abs(started - 100.0) <= 5))
    deps.set_status = lambda *a, **k: seen.update(args=a, kw=k) or {}
    monkeypatch.setattr(kill_mod, "_default_terminate",
                        lambda pid: (calls["terminate"].append(pid),
                                     alive.update(v=False))[0] or True)
    monkeypatch.setattr(kill_mod, "_default_kill",
                        lambda pid: calls["kill"].append(pid) or True)
    monkeypatch.setattr(pulse_steps, "_REAP_GRACE_SECONDS", 0)
    _devin_record(tmp_path, state="refused", resumes=2,
                  note="a tool call was rejected: uv pip install x")
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert calls["terminate"] == [4321] and calls["kill"] == []
    assert seen["args"] == ("R", "D.md", "Blocked", "In progress")
    assert out["blocked"] == ["R/D.md"]
    assert deps.pid_alive(4321) is False          # the run no longer counts as live


def test_a_terminal_devin_record_with_a_dead_pid_reaps_nothing(tmp_path, monkeypatch):
    """The reap is best-effort on a corpse, not a hazard: a pid that already
    exited needs nothing and nothing is killed — the Block still lands."""
    from agentflow_loop import kill as kill_mod
    s, seen, calls = settings(tmp_path), {}, []
    deps = _dead_devin_run(tmp_path, monkeypatch, seen)
    monkeypatch.setattr(kill_mod, "_default_terminate",
                        lambda pid: calls.append(pid) or True)
    _devin_record(tmp_path, state="refused", resumes=2,
                  note="a tool call was rejected: uv pip install x")
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert calls == []
    assert out["blocked"] == ["R/D.md"]


def test_a_live_pid_reused_by_another_process_is_never_killed(tmp_path, monkeypatch):
    """pid reuse is the one live-pid case that must not die: the recorded
    proc_started does not match the process actually holding the pid, so the
    same guard runner.pid_alive applies everywhere else says it is NOT the
    run's — provable-identity, never kill. The row still Blocks."""
    from agentflow_loop import kill as kill_mod
    s, seen, calls = settings(tmp_path), {}, []
    _devin_store(tmp_path, monkeypatch)
    deps = fake_deps([d("R", "D.md", "In progress")], [])
    deps.last_runs = lambda: {("r", "d.md"): {"pid": 4321, "proc_started": 100.0}}
    # The pid IS alive — someone else's process; its real start is ~999, the
    # record says ~100: runner.pid_alive's reuse verdict is False.
    deps.pid_alive = lambda pid, started=None: \
        started is None or abs(started - 999.0) <= 5
    deps.set_status = lambda *a, **k: seen.update(args=a, kw=k) or {}
    monkeypatch.setattr(kill_mod, "_default_terminate",
                        lambda pid: calls.append(pid) or True)
    _devin_record(tmp_path, state="refused", resumes=2,
                  note="a tool call was rejected: uv pip install x")
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert calls == []
    assert out["blocked"] == ["R/D.md"]


def test_reap_dead_tree_forces_the_kill_when_terminate_does_not_end_it(tmp_path):
    """A tree that survives the close message gets the forced kill after the
    grace window — kill._terminate's own two-step, not a second code path."""
    s = settings(tmp_path)
    calls = {"terminate": [], "kill": []}
    deps = SimpleNamespace(pid_alive=lambda pid, started=None: True)
    how = tick._reap_dead_tree(
        s, deps, {"pid": 77, "proc_started": 100.0, "repo": "R", "file": "D.md"},
        terminate=lambda pid: calls["terminate"].append(pid) or True,
        kill=lambda pid: calls["kill"].append(pid) or True,
        sleep=lambda secs: None)
    assert how == "forced"
    assert calls["terminate"] == [77] and calls["kill"] == [77]


def _reap_log(s) -> str:
    return s.log_file.read_text(encoding="utf-8") if s.log_file.exists() else ""


def test_a_legacy_run_record_without_proc_started_is_never_reaped(tmp_path, monkeypatch):
    """No recorded start time means the pid cannot be proven to still be the
    run's - a pid-only liveness check would kill whatever holds it now. The
    reap is skipped and logged; the Block (salvage/death handling) still lands."""
    from agentflow_loop import kill as kill_mod
    s, seen, calls = settings(tmp_path), {}, {"terminate": [], "kill": []}
    _devin_store(tmp_path, monkeypatch)
    deps = fake_deps([d("R", "D.md", "In progress")], [])
    deps.last_runs = lambda: {("r", "d.md"): {"pid": 4321, "proc_started": None,
                                             "repo": "R", "file": "D.md"}}
    deps.pid_alive = lambda pid, started=None: True        # a live pid, unproven
    deps.set_status = lambda *a, **k: seen.update(args=a, kw=k) or {}
    monkeypatch.setattr(kill_mod, "_default_terminate",
                        lambda pid: calls["terminate"].append(pid) or True)
    monkeypatch.setattr(kill_mod, "_default_kill",
                        lambda pid: calls["kill"].append(pid) or True)
    _devin_record(tmp_path, state="refused", resumes=2,
                  note="a tool call was rejected: uv pip install x")
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert calls == {"terminate": [], "kill": []}
    assert "reap skipped: no proc_started for pid 4321" in _reap_log(s)
    assert seen["args"] == ("R", "D.md", "Blocked", "In progress")
    assert out["blocked"] == ["R/D.md"]


def test_reap_dead_tree_skips_missing_or_unparseable_proc_started(tmp_path):
    """None, absent, empty, junk: none can prove ownership, so nothing is
    terminated, killed, or even liveness-probed."""
    s = settings(tmp_path)
    calls = {"terminate": [], "kill": [], "alive": []}
    deps = SimpleNamespace(
        pid_alive=lambda pid, started=None: calls["alive"].append(pid) or True)
    for bad in (None, "", "not-a-time", [], True, float("nan")):
        run = {"pid": 77, "repo": "R", "file": "D.md"}
        if bad is not None:
            run["proc_started"] = bad
        how = tick._reap_dead_tree(
            s, deps, run,
            terminate=lambda pid: calls["terminate"].append(pid) or True,
            kill=lambda pid: calls["kill"].append(pid) or True,
            sleep=lambda secs: None)
        assert how is None
    assert calls == {"terminate": [], "kill": [], "alive": []}
    assert _reap_log(s).count("reap skipped: no proc_started for pid 77") == 6


def test_reap_dead_tree_still_reaps_with_a_valid_proc_started(tmp_path):
    """The guarded path is unchanged: a parseable start time that matches
    reaps through kill._terminate (a numeric string is a valid time too)."""
    s = settings(tmp_path)
    calls = {"terminate": [], "kill": [], "started": []}
    deps = SimpleNamespace(pid_alive=lambda pid, started=None: calls["started"].append(
        started) or len(calls["terminate"]) == 0)
    how = tick._reap_dead_tree(
        s, deps, {"pid": 77, "proc_started": "100.5", "repo": "R", "file": "D.md"},
        terminate=lambda pid: calls["terminate"].append(pid) or True,
        kill=lambda pid: calls["kill"].append(pid) or True,
        sleep=lambda secs: None)
    assert how == "graceful"
    assert calls["terminate"] == [77] and calls["kill"] == []
    assert calls["started"][0] == 100.5


def test_a_devin_run_with_no_harness_record_keeps_the_pid_and_log_check(tmp_path, monkeypatch):
    s, seen = settings(tmp_path), {}
    deps = _dead_devin_run(tmp_path, monkeypatch, seen)
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert seen["args"] == ("R", "D.md", "Blocked", "In progress")
    assert "pid 1 is gone" in seen["kw"]["note"]
    assert out["blocked"] == ["R/D.md"]


def test_a_devin_run_with_a_fresh_resume_log_is_not_blocked(tmp_path, monkeypatch):
    """The Copier_Golden_Paths gap: no supervisor record the tick can use, the
    recorded pid dead - but recover.attempt is writing <session>-resume*.log,
    so the run is alive. The dispatch log alone going silent means nothing."""
    s, seen = settings(tmp_path), {}
    deps = _dead_devin_run(tmp_path, monkeypatch, seen)
    logs = tmp_path / "devin-logs"
    logs.mkdir()
    resume = logs / "r-d-resume1.log"
    resume.write_text("resumed and working\n", encoding="utf-8")
    os.utime(resume, (NOW.timestamp(), NOW.timestamp()))
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert seen == {} and out["blocked"] == []


def test_a_devin_run_with_a_stale_resume_log_is_still_blocked(tmp_path, monkeypatch):
    """Additive means additive: a resume log counts only while it is fresh, so
    a genuinely dead resumed run still gets its Blocked."""
    s, seen = settings(tmp_path), {}
    deps = _dead_devin_run(tmp_path, monkeypatch, seen)
    logs = tmp_path / "devin-logs"
    logs.mkdir()
    resume = logs / "r-d-resume1.log"
    resume.write_text("went quiet\n", encoding="utf-8")
    old = NOW.timestamp() - 3600
    os.utime(resume, (old, old))
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert seen["args"] == ("R", "D.md", "Blocked", "In progress")
    assert "pid 1 is gone" in seen["kw"]["note"]
    assert out["blocked"] == ["R/D.md"]


def test_a_claude_run_never_reads_the_harness_record(tmp_path, monkeypatch):
    """Claude dispatches keep the pid+log path even when a harness record for
    the same directive exists."""
    s, seen = settings(tmp_path), {}
    _devin_store(tmp_path, monkeypatch)
    _devin_record(tmp_path, state="failed_verification", note="check exited 1")
    deps = fake_deps([d("R", "D.md", "In progress", assigned="claude")], [])
    deps.last_runs = lambda: {("r", "d.md"): {"pid": 1}}
    deps.pid_alive = lambda pid: False
    deps.set_status = lambda *a, **k: seen.update(args=a, kw=k) or {}
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert seen["args"] == ("R", "D.md", "Blocked", "In progress")
    assert "pid 1 is gone" in seen["kw"]["note"]
    assert out["blocked"] == ["R/D.md"]


def _dead_run_with_log(tmp_path, monkeypatch, seen, log_text):
    """_dead_devin_run wired to the REAL runner.diagnose_run over a fixture
    dispatch log - the seam the tick's dead-run path reads, exercised end to end.
    The log is written old so liveness calls the run silent, and the session
    store is patched to no recorded refusals (its own layer is tested in
    tests_queue)."""
    from devin_cli_mcp import registry
    from directive_queue_mcp import runner as queue_runner
    deps = _dead_devin_run(tmp_path, monkeypatch, seen)
    log = tmp_path / "run.log"
    log.write_text(log_text, encoding="utf-8")
    old = NOW.timestamp() - 3600
    os.utime(log, (old, old))
    deps.last_runs = lambda: {("r", "d.md"): {"pid": 1, "log": str(log), "started": "s"}}
    deps.diagnose_run = queue_runner.diagnose_run
    monkeypatch.setattr(registry, "refused_for", lambda repo, file: [])
    return deps


def test_a_run_ending_on_the_rejection_line_blocks_with_the_cause(tmp_path, monkeypatch):
    """Run_Death_Classifier_Refusal (A): a dispatch log whose last act is
    'rejected a tool call' - the clipped near-variant smart-mode also prints -
    is a refusal-death: the row Blocks and the note names the refusal class,
    not the generic 'pid is gone' that the auto-retry would requeue."""
    s, seen = settings(tmp_path), {}
    deps = _dead_run_with_log(tmp_path, monkeypatch, seen,
                              "setting up the worktree\nrejected a tool call\n")
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert seen["args"] == ("R", "D.md", "Blocked", "In progress")
    assert "permission policy" in seen["kw"]["note"]
    assert "is gone and the directive never moved" not in seen["kw"]["note"]
    assert out["blocked"] == ["R/D.md"]


def test_a_run_that_survived_a_rejection_gets_the_generic_death_note(tmp_path, monkeypatch):
    """The directive's false-positive guard (mail #1073's cleanroom run): the
    rejection sat mid-log and the run's last act was real output - no
    refusal-death; the note is the generic dead-run wording instead."""
    s, seen = settings(tmp_path), {}
    deps = _dead_run_with_log(tmp_path, monkeypatch, seen,
                              "rejected a tool call that requires confirmation\n"
                              "uv run pytest -q\n1742 passed; reporting now\n")
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert seen["args"] == ("R", "D.md", "Blocked", "In progress")
    assert "pid 1 is gone" in seen["kw"]["note"]
    assert "permission policy" not in seen["kw"]["note"]
    assert out["blocked"] == ["R/D.md"]


def _blocked_directive(repo, name, log):
    directive = d(repo, name, "Blocked")
    directive.queue_log = log
    return directive


GENERIC_BLOCK = ("2026-09-22 11:52 · agentflow-tick · In progress → Blocked — "
                 "run pid 12 is gone and the directive never moved; started 2026-09-22 11:21")


def test_a_generic_dead_run_is_auto_retried_once(tmp_path):
    """'pid is gone and the directive never moved' means a transient death (the
    laptop was shut down) — no diagnosis, no refusal. The tick requeues it once:
    Blocked -> Queued -> Approved, and the normal Approved path dispatches it."""
    s, calls = settings(tmp_path), []
    directive = _blocked_directive("R", "Dead.md", (GENERIC_BLOCK,))
    deps = fake_deps([directive], [])
    deps.set_status = lambda *a, **k: calls.append((a, k)) or {}
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert [a[2] for a, k in calls] == ["Queued", "Approved"]
    assert [a[3] for a, k in calls] == ["Blocked", "Queued"]
    assert calls[0][1]["note"].startswith("auto-retry 1/1: run pid 12 is gone")
    assert out["retried"] == ["R/Dead.md"]


def test_a_second_generic_death_is_not_retried(tmp_path):
    """The status log already shows an auto-retry: the one retry is spent and the
    directive stays Blocked for a human."""
    s, calls = settings(tmp_path), []
    directive = _blocked_directive("R", "Dead.md", (
        GENERIC_BLOCK,
        "2026-09-22 12:10 · agentflow-tick · Blocked → Queued — auto-retry 1/1: run pid 12 is gone and the directive never moved",
        "2026-09-22 12:10 · agentflow-tick · Queued → Approved — auto-retry 1/1: run pid 12 is gone and the directive never moved",
        "2026-09-22 14:00 · agentflow-tick · In progress → Blocked — run pid 77 is gone and the directive never moved; started 2026-09-22 13:30",
    ))
    deps = fake_deps([directive], [])
    deps.set_status = lambda *a, **k: calls.append((a, k)) or {}
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert calls == [] and out["retried"] == []


def test_a_refused_run_is_never_auto_retried(tmp_path):
    """A refusal is a policy gap, not a transient death — retrying it just dies
    the same way and burns the resume budget."""
    s, calls = settings(tmp_path), []
    directive = _blocked_directive("R", "Dead.md", (
        "2026-09-22 11:52 · agentflow-tick · In progress → Blocked — a tool call was rejected: uv pip install x; resume cap reached (2/2)",
    ))
    deps = fake_deps([directive], [])
    deps.set_status = lambda *a, **k: calls.append((a, k)) or {}
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert calls == [] and out["retried"] == []


def test_a_diagnosed_or_human_block_is_not_auto_retried(tmp_path):
    s, calls = settings(tmp_path), []
    diagnosed = _blocked_directive("R", "A.md", (
        "2026-09-22 11:52 · agentflow-tick · In progress → Blocked — blocked by permission policy: a tool call needed confirmation and the run ended there; started x",
    ))
    by_hand = _blocked_directive("R", "B.md", (
        "2026-09-22 11:52 · robert-claude · Review → Blocked — needs a decision on scope",
    ))
    deps = fake_deps([diagnosed, by_hand], [])
    deps.set_status = lambda *a, **k: calls.append((a, k)) or {}
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert calls == [] and out["retried"] == []


def test_a_failed_requeue_is_reported_not_swallowed(tmp_path):
    s = settings(tmp_path)
    directive = _blocked_directive("R", "Dead.md", (GENERIC_BLOCK,))
    deps = fake_deps([directive], [])
    deps.set_status = lambda *a, **k: {"error": "cannot move Blocked -> Queued"}
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert out["retried"] == [] and any("R/Dead.md" in e for e in out["errors"])


# --- the Blocked-forever probe: landed work surfaces in Review -----------------
#
# 2026-09-30 (Already_On_Main): a row can reach Blocked by any road - a
# dispatcher stale-branch Block, a Review pre-check bounce, a human - while its
# work lands on main under other branches, and nothing ever re-examined it, so
# four directives sat Blocked for a day until Robert closed them by hand.
# Before any auto-retry the tick now asks service.landed_sha (the same verdict
# mark_done's already-on-main close uses); on a sha it writes Blocked ->
# Review with `already merged at <sha>`; on anything else the old behavior
# stands untouched. It never writes Done.


def test_a_blocked_row_surfaces_in_review_when_its_work_landed(tmp_path):
    s, calls = settings(tmp_path), []
    directive = _blocked_directive("R", "Landed.md", (
        "2026-09-30 08:00 · robert-claude · Review → Blocked — needs a decision",))
    deps = fake_deps([directive], calls)
    deps.service = SimpleNamespace(landed_sha=lambda repo, file: "abc123")
    deps.set_status = lambda *a, **k: calls.append((a, k)) or {"status": a[2]}
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert calls == [(("R", "Landed.md", "Review", "Blocked"),
                      {"note": "already merged at abc123"})]
    assert out["surfaced"] == ["R/Landed.md"]


def test_the_landed_probe_never_writes_done(tmp_path):
    """Review is the only write the probe can make - a landing proof is a
    human's evidence, not a close."""
    s, calls = settings(tmp_path), []
    directive = _blocked_directive("R", "Landed.md", (GENERIC_BLOCK,))
    deps = fake_deps([directive], calls)
    deps.service = SimpleNamespace(landed_sha=lambda repo, file: "abc123")
    deps.set_status = lambda *a, **k: calls.append((a, k)) or {"status": a[2]}
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert [a[2] for a, k in calls] == ["Review"]
    assert out["retried"] == []        # a surfaced row is never auto-retried too


def test_a_blocked_row_falls_through_when_nothing_landed(tmp_path):
    """No sha from the probe: the Blocked branch is exactly as before - a
    generic dead run still auto-retries, untouched."""
    s, calls = settings(tmp_path), []
    directive = _blocked_directive("R", "Dead.md", (GENERIC_BLOCK,))
    deps = fake_deps([directive], [])
    deps.service = SimpleNamespace(landed_sha=lambda repo, file: None)
    deps.set_status = lambda *a, **k: calls.append((a, k)) or {}
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert [a[2] for a, k in calls] == ["Queued", "Approved"]
    assert out["retried"] == ["R/Dead.md"]


def test_the_landed_probe_fails_closed_on_a_probe_exception(tmp_path):
    """A probe that blows up answers like one that proved nothing: the row
    falls through to the ordinary cause check, never to a write."""
    s, calls = settings(tmp_path), []

    def boom(repo, file):
        raise RuntimeError("git blew up")

    directive = _blocked_directive("R", "Dead.md", (GENERIC_BLOCK,))
    deps = fake_deps([directive], [])
    deps.service = SimpleNamespace(landed_sha=boom)
    deps.set_status = lambda *a, **k: calls.append((a, k)) or {}
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert [a[2] for a, k in calls] == ["Queued", "Approved"]
    assert out["retried"] == ["R/Dead.md"]


def test_the_landed_probe_is_bounded_per_tick(tmp_path):
    """Each probe is a few git reads; a pile of stale Blocked rows must not turn
    a tick into a git sweep - after LANDED_PROBE_MAX rows it stops asking."""
    s, probes = settings(tmp_path), []
    directives = [_blocked_directive("R", f"B{i:02d}.md", (
        "2026-09-30 08:00 · robert-claude · Review → Blocked — needs a decision",))
        for i in range(tick.LANDED_PROBE_MAX + 2)]
    deps = fake_deps(directives, [])
    deps.service = SimpleNamespace(
        landed_sha=lambda repo, file: probes.append(file) or "abc123")
    deps.set_status = lambda *a, **k: {"status": a[2]}
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert len(probes) == tick.LANDED_PROBE_MAX
    assert len(out["surfaced"]) == tick.LANDED_PROBE_MAX


def test_the_landed_probe_skips_a_row_it_already_surfaced(tmp_path):
    """A Blocked row whose last queue-log entry already says `already merged at`
    was already surfaced once - it is not re-probed every tick."""
    s, probes, calls = settings(tmp_path), [], []
    directive = _blocked_directive("R", "Seen.md", (
        "2026-09-30 21:00 · robert-claude · Review → Blocked — already merged at "
        "abc123, and Review bounced it on review-scope",))
    deps = fake_deps([directive], calls)
    deps.service = SimpleNamespace(
        landed_sha=lambda repo, file: probes.append(file) or "abc123")
    deps.set_status = lambda *a, **k: calls.append((a, k)) or {"status": a[2]}
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert probes == [] and calls == [] and out["surfaced"] == []


def test_the_landed_probe_is_silent_without_the_service_seam(tmp_path):
    """A deps set with no service.landed_sha (an older install, a bare test
    double) means no probe at all - the Blocked branch is exactly as before."""
    s, calls = settings(tmp_path), []
    directive = _blocked_directive("R", "Dead.md", (GENERIC_BLOCK,))
    deps = fake_deps([directive], [])
    deps.set_status = lambda *a, **k: calls.append((a, k)) or {}
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert [a[2] for a, k in calls] == ["Queued", "Approved"]


# --- the verdict seam: service.merge_verdict carries kind, sha and reason ------
#
# The probes above are the old seam; the verdict is the new one. 'merged' makes
# the same Review write a sha probe made, 'unmerged' leaves the row exactly
# where the None probe did, and 'unknown' - evidence that could not be gathered,
# like an unfetched recorded head - moves nothing: the row is skipped for the
# tick with one `merge evidence unknown for <repo>/<file>: <reason>` line. A
# deps set carrying only the sha probes still reads through the fallback.


def _verdict(kind, sha="", reason=""):
    return SimpleNamespace(kind=kind, sha=sha, reason=reason)


def test_a_blocked_row_surfaces_on_a_merged_verdict(tmp_path):
    """kind 'merged' is the same flip the sha probe made: Blocked -> Review,
    the note naming the verdict's proving sha."""
    s, calls = settings(tmp_path), []
    directive = _blocked_directive("R", "Landed.md", (
        "2026-09-30 08:00 · robert-claude · Review → Blocked — needs a decision",))
    deps = fake_deps([directive], calls)
    deps.service = SimpleNamespace(
        merge_verdict=lambda repo, file: _verdict("merged", sha="abc123"))
    deps.set_status = lambda *a, **k: calls.append((a, k)) or {"status": a[2]}
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert calls == [(("R", "Landed.md", "Review", "Blocked"),
                      {"note": "already merged at abc123"})]
    assert out["surfaced"] == ["R/Landed.md"]
    assert out["merge_unknown"] == []


def test_a_blocked_row_with_unknown_evidence_is_skipped(tmp_path):
    """'unknown' is neither landed nor dead: no Review write, no auto-retry -
    one logged line naming the reason, and the row waits for a tick that can
    measure."""
    s, calls = settings(tmp_path), []
    directive = _blocked_directive("R", "Dead.md", (GENERIC_BLOCK,))
    deps = fake_deps([directive], [])
    deps.service = SimpleNamespace(
        merge_verdict=lambda repo, file: _verdict(
            "unknown", reason="Head commit abc is only on a remote this "
                              "checkout does not carry"))
    deps.set_status = lambda *a, **k: calls.append((a, k)) or {}
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert calls == []
    assert out["surfaced"] == [] and out["retried"] == []
    assert out["merge_unknown"] == [
        "merge evidence unknown for R/Dead.md: Head commit abc is only on "
        "a remote this checkout does not carry"]


def test_a_blocked_row_with_an_unmerged_verdict_still_retries(tmp_path):
    """'unmerged' is exactly the old None: the generic dead run still
    auto-retries, untouched."""
    s, calls = settings(tmp_path), []
    directive = _blocked_directive("R", "Dead.md", (GENERIC_BLOCK,))
    deps = fake_deps([directive], [])
    deps.service = SimpleNamespace(
        merge_verdict=lambda repo, file: _verdict("unmerged"))
    deps.set_status = lambda *a, **k: calls.append((a, k)) or {}
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert [a[2] for a, k in calls] == ["Queued", "Approved"]
    assert out["retried"] == ["R/Dead.md"]
    assert out["merge_unknown"] == []


def test_the_verdict_seam_falls_back_to_the_sha_probe(tmp_path):
    """A deps set with no merge_verdict but a landed_sha probe still surfaces
    the row - the sha contract reads as merged."""
    s, calls = settings(tmp_path), []
    directive = _blocked_directive("R", "Landed.md", (
        "2026-09-30 08:00 · robert-claude · Review → Blocked — needs a decision",))
    deps = fake_deps([directive], calls)
    deps.service = SimpleNamespace(landed_sha=lambda repo, file: "abc123")
    deps.set_status = lambda *a, **k: calls.append((a, k)) or {"status": a[2]}
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert [a[2] for a, k in calls] == ["Review"]
    assert out["surfaced"] == ["R/Landed.md"]



def test_a_dead_runs_blocked_note_names_the_refused_command(tmp_path, monkeypatch):
    """The dispatch log can only say *that* a call was refused; diagnose_run also
    reads the session store, so the Blocked note can name the command."""
    s, seen = settings(tmp_path), {}
    deps = _dead_devin_run(tmp_path, monkeypatch, seen)
    deps.last_runs = lambda: {("r", "d.md"): {"pid": 1, "log": "run.log", "started": "s"}}
    deps.diagnose_run = lambda repo, file, path: "refused: exec uv pip install x: Rejected"
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert seen["args"] == ("R", "D.md", "Blocked", "In progress")
    assert "uv pip install x" in seen["kw"]["note"]
    assert out["blocked"] == ["R/D.md"]


# --- Approved with a dead run record: diagnose, never blind-redispatch --------


def test_an_approved_dead_run_with_no_branch_work_blocks(tmp_path):
    """An Approved directive whose recorded pid is dead and whose branch holds
    no commits already has known-bad history: the tick diagnoses and Blocks it
    the way the "In progress" branch does instead of redispatching every pass."""
    s, calls, seen = settings(tmp_path), [], {}
    deps = fake_deps([d("R", "Dead.md", "Approved")], calls)
    deps.last_runs = lambda: {("r", "dead.md"): {"pid": 1, "log": "run.log",
                                                 "started": "s"}}
    deps.pid_alive = lambda pid: False
    deps.branch_has_commits = lambda repo, branch: False
    deps.diagnose_run = lambda repo, file, path: "refused: exec uv pip install x: Rejected"
    deps.set_status = lambda *a, **k: seen.update(args=a, kw=k) or {}
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert seen["args"] == ("R", "Dead.md", "Blocked", "Approved")
    assert seen["kw"]["note"] == "refused: exec uv pip install x: Rejected; started s"
    assert out["blocked"] == ["R/Dead.md"]
    assert not any(c[0] == "redispatch" for c in calls if isinstance(c, tuple))


def test_an_approved_dead_run_with_branch_commits_still_redispatches(tmp_path):
    """The short-circuit is for a directive with no finished work: when its
    branch already holds commits the dead record falls through to the ordinary
    redispatch path unchanged."""
    s, calls = settings(tmp_path), []
    deps = fake_deps([d("R", "Dead.md", "Approved")], calls)
    deps.last_runs = lambda: {("r", "dead.md"): {"pid": 1, "log": "run.log",
                                                 "started": "s"}}
    deps.pid_alive = lambda pid: False
    deps.branch_has_commits = lambda repo, branch: True
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert ("redispatch", "R", "Dead.md") in calls
    assert out["dispatched"] == ["R/Dead.md"]


def test_an_approved_run_stale_before_approval_redispatches(tmp_path):
    """A run record older than the row's latest Approved stamp is stale
    history - not evidence the current approval died. It skips the Block AND
    still reaches the redispatch below; the pre-fix `continue` ate both and an
    Approved row sat silently every tick (Auto_Verify_Merge_2, 2026-09-29)."""
    s, calls = settings(tmp_path), []
    directive = d("R", "Dead.md", "Approved")
    directive.queue_log = ("- 2026-09-28 19:56 · robert · Queued → Approved — go",)
    deps = fake_deps([directive], calls)
    deps.last_runs = lambda: {("r", "dead.md"): {"pid": 1, "log": "run.log",
                                                 "started": "2026-09-27T20:06:18"}}
    deps.pid_alive = lambda pid: False
    deps.branch_has_commits = lambda repo, branch: False
    deps.set_status = lambda *a, **k: calls.append(("set_status", a)) or {}
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert ("redispatch", "R", "Dead.md") in calls
    assert out["dispatched"] == ["R/Dead.md"] and out["blocked"] == []
    assert not any(c[0] == "set_status" for c in calls)


# --- dead-pid WIP checkpoint (Small_Fixes_3, 2026-09-25; widened 2026-09-30) ----
# A run whose recorded process is already dead when the tick finds it never
# passed through smart-kill, so its autosave never ran: the Blocked note landed
# while a dirty worktree still held the work. Both dead-run paths now checkpoint
# the worktree through dead_run_wip.checkpoint - handoff._commit_wip for the
# commit, kill._push_existing for the directive branch's guarded push, and a
# push of the worktree HEAD to wip/<slug> on origin so even local-only commits
# survive the machine. The Blocked note names the wip branch and sha.
# Best-effort: missing, unsavable or already-pushed trees block as before.


def run_git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=test",
         "-c", "user.email=test@example.com", *args],
        check=True, capture_output=True, text=True)
    return result.stdout


def _salvage_repo(tmp_path, monkeypatch, workspace):
    """A real repo <workspace>/R with branch directive/r-d and its dispatch
    worktree under a WORKTREES_ROOT this test controls - the shape
    _salvage_dead_worktree expects."""
    from directive_queue_mcp import config as queue_config
    repo = Path(workspace) / "R"
    repo.mkdir(parents=True, exist_ok=True)
    run_git(tmp_path, "init", "-q", "-b", "main", str(repo))
    (repo / "README.md").write_text("r\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "init")
    bare = tmp_path / "origin.git"
    run_git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    run_git(repo, "remote", "add", "origin", str(bare))
    run_git(repo, "push", "-q", "-u", "origin", "main")
    run_git(repo, "branch", "directive/r-d")
    wt_root = tmp_path / "wt-root"
    wt_root.mkdir()
    wt = wt_root / "R--r-d"
    run_git(repo, "worktree", "add", "-q", str(wt), "directive/r-d")
    monkeypatch.setattr(queue_config, "WORKTREES_ROOT", wt_root)
    return repo, wt


def _dead_run(directives, seen):
    """The dead-pid shape: a run record with pid 1, pid_alive always False, the
    Blocked write captured in `seen`."""
    deps = fake_deps(directives, [])
    deps.last_runs = lambda: {("r", "d.md"): {"pid": 1, "started": "s"}}
    deps.pid_alive = lambda pid: False
    deps.set_status = lambda *a, **k: seen.update(args=a, kw=k) or {}
    return deps


def test_a_dead_runs_dirty_worktree_is_salvaged_and_pushed(tmp_path, monkeypatch):
    """The Small_Fixes_3 gap closed: the WIP is committed on the branch before
    the Block, the directive branch's guarded push still fires when origin
    already has it, and the checkpoint lands on wip/<slug> with the note naming
    where the work went."""
    s, seen = settings(tmp_path), {}
    _devin_store(tmp_path, monkeypatch)
    repo, wt = _salvage_repo(tmp_path, monkeypatch, s.workspace)
    run_git(repo, "push", "-q", "origin", "directive/r-d")  # origin knows the branch
    (wt / "the-work.txt").write_text("unsaved\n", encoding="utf-8")
    deps = _dead_run([d("R", "D.md", "In progress", branch="directive/r-d")], seen)

    out = tick.queue_maintenance(s, deps, NOW, 0)

    sha = run_git(wt, "rev-parse", "HEAD").strip()
    assert out["blocked"] == ["R/D.md"]
    assert seen["args"] == ("R", "D.md", "Blocked", "In progress")
    assert f"wip/r-d@{sha[:7]} pushed" in seen["kw"]["note"]
    remote = run_git(repo, "ls-remote", "origin", "refs/heads/directive/r-d").split()[0]
    assert remote == sha
    remote = run_git(repo, "ls-remote", "origin", "refs/heads/wip/r-d").split()[0]
    assert remote == sha


def test_a_dead_runs_clean_worktree_blocks_as_before(tmp_path, monkeypatch):
    """Nothing to save, nothing added: a clean worktree whose HEAD is already on
    origin's copy of the branch gets exactly the note it always did."""
    s, seen = settings(tmp_path), {}
    _devin_store(tmp_path, monkeypatch)
    repo, _ = _salvage_repo(tmp_path, monkeypatch, s.workspace)
    run_git(repo, "push", "-q", "origin", "directive/r-d")  # origin is current
    deps = _dead_run([d("R", "D.md", "In progress", branch="directive/r-d")], seen)

    out = tick.queue_maintenance(s, deps, NOW, 0)

    assert out["blocked"] == ["R/D.md"]
    assert "pid 1 is gone" in seen["kw"]["note"]
    assert "wip/" not in seen["kw"]["note"]
    assert not run_git(repo, "ls-remote", "origin", "refs/heads/wip/r-d").split()


def test_a_dead_run_with_no_worktree_says_so(tmp_path, monkeypatch):
    """No worktree directory at all - the checkpoint reports it in the note and
    the Block lands as usual."""
    s, seen = settings(tmp_path), {}
    _devin_store(tmp_path, monkeypatch)
    from directive_queue_mcp import config as queue_config
    monkeypatch.setattr(queue_config, "WORKTREES_ROOT", tmp_path / "wt-root")
    deps = _dead_run([d("R", "D.md", "In progress", branch="directive/r-d")], seen)

    out = tick.queue_maintenance(s, deps, NOW, 0)

    assert out["blocked"] == ["R/D.md"]
    assert "pid 1 is gone" in seen["kw"]["note"]
    assert "no worktree to checkpoint" in seen["kw"]["note"]


# --- a dead run whose branch already merged surfaces in Review ---------------
#
# 2026-09-28 (MCP_Entities D3): the run died after its PR merged, the row stayed
# In progress, and the sweep's only move was Blocked - which hid work that was
# already on main. When service.merged_branch_sha proves the merge, the tick -
# a dispatcher-class actor - writes Review instead. Done stays the delegate's
# bounded edge; the tick never writes it.


def _dead_run_merged(directives, seen, sha):
    """_dead_run plus the merged-branch probe seam answering `sha` (None for
    unmerged/unknown), and a set_status that reports the status it wrote."""
    deps = _dead_run(directives, seen)
    deps.service = SimpleNamespace(merged_branch_sha=lambda repo, file: sha)
    deps.set_status = lambda *a, **k: seen.update(args=a, kw=k) or {"status": a[2]}
    return deps


def test_a_dead_run_whose_branch_merged_surfaces_in_review(tmp_path, monkeypatch):
    s, seen = settings(tmp_path), {}
    _devin_store(tmp_path, monkeypatch)
    from directive_queue_mcp import config as queue_config
    monkeypatch.setattr(queue_config, "WORKTREES_ROOT", tmp_path / "wt-root")
    deps = _dead_run_merged([d("R", "D.md", "In progress", assigned="claude",
                               branch="directive/r-d")], seen, "abc123")

    out = tick.queue_maintenance(s, deps, NOW, 0)

    assert seen["args"] == ("R", "D.md", "Review", "In progress")
    assert out["surfaced"] == ["R/D.md"]
    assert out["blocked"] == [] and out["errors"] == []


def test_a_dead_run_surfaces_in_review_never_done(tmp_path, monkeypatch):
    # The tick's close authority stops at Review: pinning the write target is
    # the point of the seam, so say it outright.
    s, seen = settings(tmp_path), {}
    _devin_store(tmp_path, monkeypatch)
    from directive_queue_mcp import config as queue_config
    monkeypatch.setattr(queue_config, "WORKTREES_ROOT", tmp_path / "wt-root")
    deps = _dead_run_merged([d("R", "D.md", "In progress", assigned="claude",
                               branch="directive/r-d")], seen, "abc123")

    tick.queue_maintenance(s, deps, NOW, 0)

    assert seen["args"][2] == "Review"


def test_a_dead_run_unmerged_still_blocks(tmp_path, monkeypatch):
    s, seen = settings(tmp_path), {}
    _devin_store(tmp_path, monkeypatch)
    from directive_queue_mcp import config as queue_config
    monkeypatch.setattr(queue_config, "WORKTREES_ROOT", tmp_path / "wt-root")
    deps = _dead_run_merged([d("R", "D.md", "In progress", assigned="claude",
                               branch="directive/r-d")], seen, None)

    out = tick.queue_maintenance(s, deps, NOW, 0)

    assert seen["args"] == ("R", "D.md", "Blocked", "In progress")
    assert out["blocked"] == ["R/D.md"] and out["surfaced"] == []


def test_a_dead_run_blocks_when_the_probe_raises(tmp_path, monkeypatch):
    # A git failure inside merged_branch_sha must leave the sweep exactly where
    # it was: the ordinary Blocked write, never a half-answered Review.
    s, seen = settings(tmp_path), {}
    _devin_store(tmp_path, monkeypatch)
    from directive_queue_mcp import config as queue_config
    monkeypatch.setattr(queue_config, "WORKTREES_ROOT", tmp_path / "wt-root")
    deps = _dead_run([d("R", "D.md", "In progress", assigned="claude",
                        branch="directive/r-d")], seen)

    def boom(repo, file):
        raise OSError("simulated git failure")
    deps.service = SimpleNamespace(merged_branch_sha=boom)

    out = tick.queue_maintenance(s, deps, NOW, 0)

    assert seen["args"] == ("R", "D.md", "Blocked", "In progress")
    assert out["blocked"] == ["R/D.md"] and out["surfaced"] == []


def test_a_dead_run_with_unknown_evidence_is_skipped(tmp_path, monkeypatch):
    # An unverifiable merge state - an unfetched recorded head, a target that
    # cannot be measured - is neither a Review write nor a Blocked one: the
    # row is skipped for the tick with the reason logged, and the worktree
    # checkpoint never fires.
    s, seen = settings(tmp_path), {}
    _devin_store(tmp_path, monkeypatch)
    from directive_queue_mcp import config as queue_config
    monkeypatch.setattr(queue_config, "WORKTREES_ROOT", tmp_path / "wt-root")
    deps = _dead_run([d("R", "D.md", "In progress", assigned="claude",
                        branch="directive/r-d")], seen)
    deps.service = SimpleNamespace(
        merge_verdict=lambda repo, file: _verdict("unknown", reason="head unfetched"))

    out = tick.queue_maintenance(s, deps, NOW, 0)

    assert seen == {}
    assert out["blocked"] == [] and out["surfaced"] == []
    assert out["merge_unknown"] == [
        "merge evidence unknown for R/D.md: head unfetched"]


def test_a_dead_run_surfaces_on_a_merged_verdict(tmp_path, monkeypatch):
    # The verdict seam's merged answer makes the same Review write the sha
    # probe made - the fallback is for seams that predate merge_verdict.
    s, seen = settings(tmp_path), {}
    _devin_store(tmp_path, monkeypatch)
    from directive_queue_mcp import config as queue_config
    monkeypatch.setattr(queue_config, "WORKTREES_ROOT", tmp_path / "wt-root")
    deps = _dead_run([d("R", "D.md", "In progress", assigned="claude",
                        branch="directive/r-d")], seen)
    deps.service = SimpleNamespace(
        merge_verdict=lambda repo, file: _verdict("merged", sha="abc123"))
    deps.set_status = lambda *a, **k: seen.update(args=a, kw=k) or {"status": a[2]}

    out = tick.queue_maintenance(s, deps, NOW, 0)

    assert seen["args"] == ("R", "D.md", "Review", "In progress")
    assert out["surfaced"] == ["R/D.md"] and out["merge_unknown"] == []


def test_a_terminal_devin_run_with_a_merged_branch_surfaces(tmp_path, monkeypatch):
    # The supervisor-verdict path takes the same Review edge: the merge is the
    # evidence the work finished, whoever judged the run dead.
    s, seen = settings(tmp_path), {}
    deps = _dead_devin_run(tmp_path, monkeypatch, seen)
    deps.service = SimpleNamespace(merged_branch_sha=lambda repo, file: "abc123")
    deps.set_status = lambda *a, **k: seen.update(args=a, kw=k) or {"status": a[2]}
    _devin_record(tmp_path, state="failed_verification", note="check exited 1")

    out = tick.queue_maintenance(s, deps, NOW, 0)

    assert seen["args"] == ("R", "D.md", "Review", "In progress")
    assert out["surfaced"] == ["R/D.md"] and out["blocked"] == []


def test_the_salvage_commit_leaves_the_junk_behind(tmp_path, monkeypatch):
    """The exclusion pathspec, exercised for real: a literal Windows-reserved
    `nul` file a stray redirect can write, .devin-scratch/ and a *.tmp are all
    left untracked while the actual work is committed."""
    s, seen = settings(tmp_path), {}
    _devin_store(tmp_path, monkeypatch)
    repo, wt = _salvage_repo(tmp_path, monkeypatch, s.workspace)
    (wt / "the-work.txt").write_text("unsaved\n", encoding="utf-8")
    (wt / ".devin-scratch").mkdir()
    (wt / ".devin-scratch" / "note.txt").write_text("scratch\n", encoding="utf-8")
    (wt / "partial.tmp").write_text("half\n", encoding="utf-8")
    # `nul` is a device name Windows refuses through the ordinary API; the \\?\
    # prefix writes the real file a stray `... > nul` under a Unix-minded tool
    # can leave behind.
    nul = wt / "nul"
    (Path("\\\\?\\" + str(nul)) if os.name == "nt" else nul).write_text(
        "junk\n", encoding="utf-8")
    deps = _dead_run([d("R", "D.md", "In progress", branch="directive/r-d")], seen)

    out = tick.queue_maintenance(s, deps, NOW, 0)

    assert out["blocked"] == ["R/D.md"]
    sha = run_git(wt, "rev-parse", "HEAD").strip()
    assert f"wip/r-d@{sha[:7]} pushed" in seen["kw"]["note"]
    committed = run_git(wt, "show", "--format=", "--name-only", "HEAD").split()
    assert committed == ["the-work.txt"]
    left = run_git(wt, "status", "--porcelain")
    assert "?? nul" in left and "?? .devin-scratch/" in left and "?? partial.tmp" in left


# --- the smart wake limit: minutes and count are both gates, auto yields in the reserve ---

def usage(minutes):
    return lambda s, now: {"minutes_today": minutes, "runs_today": 0}


def test_the_minutes_ceiling_trips_while_the_count_is_under_the_backstop(tmp_path):
    s, notes, calls = settings(tmp_path), Notes(), []
    s.limits = Limits(1, 5, 4, max_wake_minutes_per_day=100)
    ds = [d("R", f"D{i}.md", "Review", branch=f"b{i}") for i in range(3)]
    out = tick.run(s, NOW, deps=fake_deps(ds, calls), notifier=notes, check_accounts=OK,
                   check_ram=lambda s: (True, ""), wake_usage=usage(310.0))
    assert out["written"] == 0 and out["wakes_today"] == 0
    caps = [line for line in notes.lines if "cap" in line]
    assert len(caps) == 1 and "wake-minutes" in caps[0]
    assert "0 wakes" in caps[0] and "310 of 100 wake-minutes" in caps[0]


def test_the_count_backstop_trips_while_minutes_are_under_the_ceiling(tmp_path):
    s, notes, calls = settings(tmp_path), Notes(), []
    s.limits = Limits(1, 2, 4, max_wake_minutes_per_day=480)
    s.state_dir.mkdir(parents=True)
    st.save(st.State(day=NOW.strftime("%Y-%m-%d"), wakes=2), s.state_file)
    ds = [d("R", "A.md", "Review", branch="a")]
    out = tick.run(s, NOW, deps=fake_deps(ds, calls), notifier=notes, check_accounts=OK,
                   check_ram=lambda s: (True, ""), wake_usage=usage(10.0))
    assert out["written"] == 0
    caps = [line for line in notes.lines if "cap" in line]
    assert len(caps) == 1 and "wake-count" in caps[0]
    assert "2 wakes" in caps[0] and "10 of 480 wake-minutes" in caps[0]


def test_inside_the_reserve_auto_wakes_yield_but_review_work_proceeds(tmp_path):
    s, notes, calls = settings(tmp_path), Notes(), []
    s.limits = Limits(1, 10, 4, max_wake_minutes_per_day=100, wake_reserve_minutes=60)
    ds = [d("R", "Auto_Tidy.md", "Review", branch="a"), d("R", "Fix.md", "Review", branch="b")]
    out = tick.run(s, NOW, deps=fake_deps(ds, calls), notifier=notes, check_accounts=OK,
                   check_ram=lambda s: (True, ""), wake_usage=usage(50.0))   # 50 left < 60
    assert out["written"] == 1
    assert [t["file"] for t in calls if isinstance(t, dict)] == ["Fix.md"]
    saved = st.load(s.state_file)
    assert saved.wakes == 1
    assert not any("Auto_Tidy" in k for k in saved.handled)   # deferred, not dropped


def test_outside_the_reserve_auto_wakes_proceed_and_carry_the_marker(tmp_path):
    s, notes, calls = settings(tmp_path), Notes(), []
    s.limits = Limits(1, 10, 4, max_wake_minutes_per_day=100, wake_reserve_minutes=60)
    ds = [d("R", "Auto_Tidy.md", "Review", branch="a"), d("R", "Fix.md", "Review", branch="b")]
    out = tick.run(s, NOW, deps=fake_deps(ds, calls), notifier=notes, check_accounts=OK,
                   check_ram=lambda s: (True, ""), wake_usage=usage(10.0))   # 90 left >= 60
    assert out["written"] == 2
    markers = {inbox.read(p)["file"]: inbox.read(p)["auto"] for p in inbox.pending(s.done)}
    assert markers == {"Auto_Tidy.md": True, "Fix.md": False}


def test_the_cap_notice_fires_once_and_the_day_rolls_both_dimensions(tmp_path):
    s, notes, calls = settings(tmp_path), Notes(), []
    s.limits = Limits(1, 10, 4, max_wake_minutes_per_day=100)
    by_day = lambda s_, now: {"minutes_today": 150.0 if now.day == NOW.day else 0.0}
    ds = [d("R", "A.md", "Review", branch="a")]
    tick.run(s, NOW, deps=fake_deps(ds, calls), notifier=notes, check_accounts=OK,
             check_ram=lambda s: (True, ""), wake_usage=by_day)
    tick.run(s, NOW, deps=fake_deps(ds, calls), notifier=notes, check_accounts=OK,
             check_ram=lambda s: (True, ""), wake_usage=by_day)
    assert sum("cap" in line for line in notes.lines) == 1     # still once per day
    ds2 = [d("R", "B.md", "Review", branch="b")]
    out = tick.run(s, NOW + timedelta(days=1), deps=fake_deps(ds2, calls), notifier=notes,
                   check_accounts=OK, check_ram=lambda s: (True, ""), wake_usage=by_day)
    assert out["written"] == 1                                  # wakes and minutes both reset


def test_without_a_budget_section_the_gate_stays_count_only(tmp_path):
    s = settings(tmp_path)                                      # no .budget attribute at all
    assert tick._wake_usage(s, NOW.astimezone()) is None


def test_a_budget_install_with_no_runs_measures_zero_minutes(tmp_path):
    s, notes, calls = settings(tmp_path), Notes(), []
    s.budget = {"max_minutes_per_day": 900}
    s.dispatch_logs = s.state_dir / "dispatch_logs"             # no runs.jsonl -> zeros
    ds = [d("R", "A.md", "Review", branch="a")]
    out = tick.run(s, NOW, deps=fake_deps(ds, calls), notifier=notes, check_accounts=OK,
                   check_ram=lambda s: (True, ""), check_budget=lambda s_, now: {"agents": []})
    assert out["written"] == 1


def test_an_unreadable_minutes_source_never_stops_the_loop(tmp_path):
    s, notes, calls = settings(tmp_path), Notes(), []
    broken = lambda s_, now: 1 / 0
    ds = [d("R", "A.md", "Review", branch="a")]
    out = tick.run(s, NOW, deps=fake_deps(ds, calls), notifier=notes, check_accounts=OK,
                   check_ram=lambda s: (True, ""), wake_usage=broken)
    assert out["written"] == 1


# --- the claude side of the pool: <state_dir>/wake-minutes.jsonl --------------

def test_a_headless_wake_appends_its_minutes_to_the_ledger(tmp_path):
    s, notes, calls = settings(tmp_path), Notes(), []
    ds = [d("R", "A.md", "Review", branch="a")]
    out = tick.run(s, NOW, deps=fake_deps(ds, calls), notifier=notes, check_accounts=OK,
                   check_ram=lambda s: (True, ""), wake_usage=usage(0.0))
    assert out["headless"] == 1
    lines = (s.state_dir / "wake-minutes.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["agent"] == "claude" and rec["kind"] == "review"
    assert rec["id"] and rec["started"] and rec["minutes"] >= 0


def test_a_dying_headless_wake_still_charges_the_ledger(tmp_path):
    """The minutes were spent whether or not the run produced an outcome."""
    s, notes, calls = settings(tmp_path), Notes(), []
    trig = inbox.new_trigger("review", NOW, "review:R/X.md@abc", True, repo="R",
                             file="X.md", branch="b", sha="abc")
    inbox.write(trig, s.inbox)
    deps = fake_deps([], calls)
    def boom(t):
        raise RuntimeError("spawn died")
    deps.run_headless = boom
    tick.run(s, NOW, deps=deps, notifier=notes, check_accounts=OK,
             check_ram=lambda s: (True, ""), wake_usage=usage(0.0))
    lines = (s.state_dir / "wake-minutes.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["id"] == trig["id"]


def test_wake_usage_combines_devin_runs_and_the_claude_ledger(tmp_path):
    s = settings(tmp_path)
    s.budget = {"max_minutes_per_day": 900}
    s.dispatch_logs = s.state_dir / "dispatch_logs"
    s.state_dir.mkdir(parents=True)
    s.dispatch_logs.mkdir()
    log = s.state_dir / "d.log"                     # a finished devin run: started 08:00,
    log.write_text("done", encoding="utf-8")        # last log write 09:00 -> 60 minutes
    stamp = datetime(2026, 9, 21, 9, 0).timestamp()
    os.utime(log, (stamp, stamp))
    (s.dispatch_logs / "runs.jsonl").write_text(json.dumps(
        {"repo": "R", "file": "D.md", "agent": "devin", "pid": 0,
         "started": "2026-09-21T08:00:00", "log": str(log)}) + "\n", encoding="utf-8")
    (s.state_dir / "wake-minutes.jsonl").write_text(json.dumps(
        {"agent": "claude", "kind": "review", "id": "w1",
         "started": "2026-09-21T09:30:00", "minutes": 37.5}) + "\n", encoding="utf-8")
    u = tick._wake_usage(s, NOW.astimezone())
    assert abs(u["minutes_today"] - 97.5) < 0.01    # 60 devin + 37.5 claude: one pool
    assert u["runs_today"] == 1                     # claude wakes add minutes, not a devin run


def test_the_claude_ledger_trips_the_minute_ceiling(tmp_path):
    s, notes, calls = settings(tmp_path), Notes(), []
    s.budget = {"max_minutes_per_day": 900}
    s.dispatch_logs = s.state_dir / "dispatch_logs"  # no runs.jsonl -> 0 devin minutes
    s.limits = Limits(1, 10, 4, max_wake_minutes_per_day=100)
    s.state_dir.mkdir(parents=True)
    (s.state_dir / "wake-minutes.jsonl").write_text(json.dumps(
        {"agent": "claude", "kind": "review", "id": "w1",
         "started": "2026-09-21T08:00:00", "minutes": 105.0}) + "\n", encoding="utf-8")
    ds = [d("R", "A.md", "Review", branch="a")]
    out = tick.run(s, NOW, deps=fake_deps(ds, calls), notifier=notes, check_accounts=OK,
                   check_ram=lambda s: (True, ""), check_budget=lambda s_, n: {"agents": []})
    assert out["written"] == 0 and out["headless"] == 0
    caps = [line for line in notes.lines if "cap" in line]
    assert len(caps) == 1 and "105 of 100 wake-minutes" in caps[0]


def test_the_claude_ledger_holds_autos_back_inside_the_reserve(tmp_path):
    s, notes, calls = settings(tmp_path), Notes(), []
    s.budget = {"max_minutes_per_day": 900}
    s.dispatch_logs = s.state_dir / "dispatch_logs"
    s.limits = Limits(1, 10, 4, max_wake_minutes_per_day=100, wake_reserve_minutes=60)
    s.state_dir.mkdir(parents=True)
    (s.state_dir / "wake-minutes.jsonl").write_text(json.dumps(
        {"agent": "claude", "kind": "review", "id": "w1",
         "started": "2026-09-21T08:00:00", "minutes": 50.0}) + "\n", encoding="utf-8")
    ds = [d("R", "Auto_Tidy.md", "Review", branch="a"), d("R", "Fix.md", "Review", branch="b")]
    out = tick.run(s, NOW, deps=fake_deps(ds, calls), notifier=notes, check_accounts=OK,
                   check_ram=lambda s: (True, ""), check_budget=lambda s_, n: {"agents": []})
    assert out["written"] == 1                       # 50 left < 60 reserve: the auto yields
    assert [t["file"] for t in calls if isinstance(t, dict)] == ["Fix.md"]


# --- wake_pool: which measured pool the cap and reserve track ------------------

def _budget_settings(tmp_path):
    """A settings() that measures minutes: [budget] on, dispatch_logs under
    state_dir. No runs.jsonl or wake-minutes.jsonl until a test writes them."""
    s = settings(tmp_path)
    s.budget = {"max_minutes_per_day": 900}
    s.dispatch_logs = s.state_dir / "dispatch_logs"
    s.state_dir.mkdir(parents=True)
    s.dispatch_logs.mkdir()
    return s


def _devin_run(s, minutes, started="2026-09-21T08:00:00"):
    """One finished devin dispatch in runs.jsonl: minutes = log mtime - started."""
    log = s.state_dir / "d.log"
    log.write_text("done", encoding="utf-8")
    stamp = (datetime.fromisoformat(started) + timedelta(minutes=minutes)).timestamp()
    os.utime(log, (stamp, stamp))
    with open(s.dispatch_logs / "runs.jsonl", "a", encoding="utf-8") as h:
        h.write(json.dumps({"repo": "R", "file": "D.md", "agent": "devin", "pid": 0,
                            "started": started, "log": str(log)}) + "\n")


def _wake_ledger(s, minutes, started="2026-09-21T08:00:00"):
    """One claude headless wake appended to the wake-minutes ledger."""
    with open(s.state_dir / "wake-minutes.jsonl", "a", encoding="utf-8") as h:
        h.write(json.dumps({"agent": "claude", "kind": "review", "id": "w",
                            "started": started, "minutes": minutes}) + "\n")


def claude_limit_picture(ok=False):
    return {"agents": [{"agent": "claude", "ok": ok,
                        "reason": "window ~10% used" if ok else "session limit hit",
                        "back_at": None}]}


def test_wake_pool_devin_still_sums_both_ledgers(tmp_path):
    """Explicit "devin" reproduces the unset behaviour: devin dispatch minutes
    plus the claude wake ledger - one pool that sees every unattended run."""
    s = _budget_settings(tmp_path)
    s.limits = Limits(1, 10, 4, wake_pool="devin")
    _devin_run(s, 60.0)
    _wake_ledger(s, 37.5)
    u = tick._wake_usage(s, NOW.astimezone())
    assert abs(u["minutes_today"] - 97.5) < 0.01


def test_wake_pool_claude_reads_the_wake_ledger_alone(tmp_path):
    s = _budget_settings(tmp_path)
    s.limits = Limits(1, 10, 4, wake_pool="claude")
    _devin_run(s, 60.0)
    _wake_ledger(s, 37.5)
    assert tick._wake_usage(s, NOW.astimezone())["minutes_today"] == 37.5


def test_wake_pool_either_reports_the_tighter_pool(tmp_path):
    s = _budget_settings(tmp_path)
    s.limits = Limits(1, 10, 4, wake_pool="either")
    _devin_run(s, 60.0)
    _wake_ledger(s, 37.5)
    assert tick._wake_usage(s, NOW.astimezone())["minutes_today"] == 60.0


def test_a_claude_pool_install_never_spends_devin_dispatch_minutes(tmp_path):
    """wake_pool="claude" on the Tower: a heavy devin day does not touch the
    wake-minute cap - the scarce pool is the claude window."""
    s, notes, calls = _budget_settings(tmp_path), Notes(), []
    s.limits = Limits(1, 10, 4, max_wake_minutes_per_day=100, wake_pool="claude")
    _devin_run(s, 400.0, started="2026-09-21T00:30:00")   # 400 > cap: "devin" would trip
    ds = [d("R", "A.md", "Review", branch="a")]
    out = tick.run(s, NOW, deps=fake_deps(ds, calls), notifier=notes, check_accounts=OK,
                   check_ram=lambda s: (True, ""), check_budget=lambda s_, n: {"agents": []})
    assert out["written"] == 1


def test_the_claude_pool_ceiling_trips_on_the_ledger_alone(tmp_path):
    s, notes, calls = _budget_settings(tmp_path), Notes(), []
    s.limits = Limits(1, 10, 4, max_wake_minutes_per_day=100, wake_pool="claude")
    _devin_run(s, 60.0)
    _wake_ledger(s, 105.0)
    ds = [d("R", "A.md", "Review", branch="a")]
    out = tick.run(s, NOW, deps=fake_deps(ds, calls), notifier=notes, check_accounts=OK,
                   check_ram=lambda s: (True, ""), check_budget=lambda s_, n: {"agents": []})
    assert out["written"] == 0
    caps = [line for line in notes.lines if "cap" in line]
    assert len(caps) == 1 and "105 of 100 wake-minutes" in caps[0]  # devin's 60 excluded


def test_either_gates_on_the_tighter_pool_not_the_sum(tmp_path):
    """60 devin + 50 claude: under "devin" the sum (110) is over the 100 cap;
    under "either" the tighter pool (60) is still under, and the wake writes."""
    s, notes, calls = _budget_settings(tmp_path / "a"), Notes(), []
    s.limits = Limits(1, 10, 4, max_wake_minutes_per_day=100, wake_pool="either")
    _devin_run(s, 60.0)
    _wake_ledger(s, 50.0)
    ds = [d("R", "A.md", "Review", branch="a")]
    out = tick.run(s, NOW, deps=fake_deps(ds, calls), notifier=notes, check_accounts=OK,
                   check_ram=lambda s: (True, ""), check_budget=lambda s_, n: {"agents": []})
    assert out["written"] == 1
    s2, calls2 = _budget_settings(tmp_path / "b"), []
    s2.limits = Limits(1, 10, 4, max_wake_minutes_per_day=100)      # "devin": the sum
    _devin_run(s2, 60.0)
    _wake_ledger(s2, 50.0)
    out2 = tick.run(s2, NOW, deps=fake_deps([d("R", "A.md", "Review", branch="a")], calls2),
                    notifier=Notes(), check_accounts=OK, check_ram=lambda s_: (True, ""),
                    check_budget=lambda s_, n: {"agents": []})
    assert out2["written"] == 0


def test_a_claude_limit_calibrates_the_claude_pool(tmp_path):
    """Per-pool self-calibration: a claude limit records the wake ledger's
    minutes at the hit as the claude pool's observed capacity."""
    s, notes, calls = _budget_settings(tmp_path), Notes(), []
    s.limits = Limits(1, 24, 4, max_wake_minutes_per_day=600, wake_pool="claude")
    _wake_ledger(s, 300.0)
    tick.run(s, NOW, deps=fake_deps([], calls), notifier=notes, check_accounts=OK,
             check_ram=lambda s_: (True, ""),
             check_budget=lambda s_, n: claude_limit_picture())
    saved = st.load(s.state_file)
    assert saved.observed_capacity_claude == {"at": NOW.isoformat(), "minutes": 300.0,
                                            "source": "wake-ledger"}
    assert saved.observed_capacity == {}          # a claude row never fills the devin slot
    # The tightened ceiling (min(600, 300) = 300) binds on the next healthy tick.
    ok = claude_limit_picture(ok=True)
    ds = [d("R", "A.md", "Review", branch="a")]
    out = tick.run(s, NOW + timedelta(minutes=30), deps=fake_deps(ds, calls),
                   notifier=notes, check_accounts=OK, check_ram=lambda s_: (True, ""),
                   check_budget=lambda s_, n: ok)
    assert out["written"] == 0


def test_a_claude_limit_with_an_empty_ledger_records_no_capacity(tmp_path):
    """A claude limit with zero wake-ledger minutes is no capacity observation -
    the limit came from interactive use, which the ledger deliberately never
    sees (spec B2). The rate halving still fires."""
    s, notes, calls = _budget_settings(tmp_path), Notes(), []
    s.limits = Limits(1, 24, 4, max_wake_minutes_per_day=600, wake_pool="claude")
    tick.run(s, NOW, deps=fake_deps([], calls), notifier=notes, check_accounts=OK,
             check_ram=lambda s_: (True, ""),
             check_budget=lambda s_, n: claude_limit_picture())
    saved = st.load(s.state_file)
    assert saved.observed_capacity_claude == {} and saved.rate_factor == 0.5


def test_a_claude_pool_install_ignores_the_devin_observation(tmp_path):
    """Per-pool means the OTHER pool's calibration does not bind: under
    wake_pool="claude" a devin-observed capacity never clamps the wake ceiling."""
    s, notes, calls = _budget_settings(tmp_path), Notes(), []
    s.limits = Limits(1, 24, 4, max_wake_minutes_per_day=600, wake_pool="claude")
    _wake_ledger(s, 350.0)
    tick.run(s, NOW, deps=fake_deps([], calls), notifier=notes, check_accounts=OK,
             check_ram=lambda s_: (True, ""),
             check_budget=lambda s_, n: devin_limit_picture(minutes=300.0))
    assert st.load(s.state_file).observed_capacity["minutes"] == 300.0
    ok = {"agents": [{"agent": "devin", "ok": True, "reason": "within ceilings",
                      "back_at": None}]}
    ds = [d("R", "A.md", "Review", branch="a")]
    out = tick.run(s, NOW + timedelta(minutes=30), deps=fake_deps(ds, calls),
                   notifier=notes, check_accounts=OK, check_ram=lambda s_: (True, ""),
                   check_budget=lambda s_, n: ok)
    assert out["written"] == 1     # ledger 350 < 600 configured; the 300 obs is devin's


def test_under_either_a_claude_observation_tightens_too(tmp_path):
    s, notes, calls = _budget_settings(tmp_path), Notes(), []
    s.limits = Limits(1, 24, 4, max_wake_minutes_per_day=600, wake_pool="either")
    _wake_ledger(s, 300.0)
    tick.run(s, NOW, deps=fake_deps([], calls), notifier=notes, check_accounts=OK,
             check_ram=lambda s_: (True, ""),
             check_budget=lambda s_, n: claude_limit_picture())
    assert st.load(s.state_file).observed_capacity_claude["minutes"] == 300.0
    _wake_ledger(s, 50.0)                                # the ledger now totals 350
    ok = claude_limit_picture(ok=True)
    ds = [d("R", "A.md", "Review", branch="a")]
    out = tick.run(s, NOW + timedelta(minutes=30), deps=fake_deps(ds, calls),
                   notifier=notes, check_accounts=OK, check_ram=lambda s_: (True, ""),
                   check_budget=lambda s_, n: ok)
    assert out["written"] == 0
    caps = [line for line in notes.lines if "cap" in line]
    assert len(caps) == 1 and "350 of 300 wake-minutes" in caps[0]


def test_under_either_a_devin_observation_still_tightens(tmp_path):
    """either: each pool keeps its own observed capacity - a real devin limit
    clamps the ceiling exactly as under "devin"."""
    s, notes, calls = _budget_settings(tmp_path), Notes(), []
    s.limits = Limits(1, 24, 4, max_wake_minutes_per_day=600, wake_pool="either")
    tick.run(s, NOW, deps=fake_deps([], calls), notifier=notes, check_accounts=OK,
             check_ram=lambda s_: (True, ""),
             check_budget=lambda s_, n: devin_limit_picture(minutes=300.0))
    assert st.load(s.state_file).observed_capacity["minutes"] == 300.0
    _devin_run(s, 310.0, started="2026-09-21T00:00:00")
    ok = {"agents": [{"agent": "devin", "ok": True, "reason": "within ceilings",
                      "back_at": None}]}
    ds = [d("R", "A.md", "Review", branch="a")]
    out = tick.run(s, NOW + timedelta(minutes=30), deps=fake_deps(ds, calls),
                   notifier=notes, check_accounts=OK, check_ram=lambda s_: (True, ""),
                   check_budget=lambda s_, n: ok)
    assert out["written"] == 0
    caps = [line for line in notes.lines if "cap" in line]
    assert len(caps) == 1 and "310 of 300 wake-minutes" in caps[0]


def real_directive(tmp_path, repo="R", name="D.md"):
    """A directive file that actually exists, so the pre-check can read it."""
    path = tmp_path / "ws" / repo / "docs" / "directives" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# D\n", encoding="utf-8")
    item = d(repo, name, "Review")
    item.path = path
    return item


def test_precheck_blocks_a_failing_review_without_a_claude_run(tmp_path, monkeypatch):
    # The verdict the detached precheck-run worker wrote: the tick collects it
    # and applies the block - the check itself never ran inline.
    s, calls = settings(tmp_path), []
    s.review = {"enabled": True}
    item = real_directive(tmp_path, name="Bad.md")
    from agentflow_loop import precheck
    monkeypatch.setattr(precheck, "collect",
                        lambda *a, **k: precheck.Verdict("block", "no commits beyond main", []))
    statuses = []
    deps = fake_deps([item], calls)
    deps.set_status = lambda *a, **k: statuses.append((a, k)) or {}
    tick.run(s, NOW, deps=deps, notifier=Notes(), check_accounts=OK, check_ram=lambda s: (True, ""))
    assert statuses[0][0] == ("R", "Bad.md", "Blocked", "Review")
    assert statuses[0][1]["note"] == "pre-check: no commits beyond main"
    # The key is recorded like a written trigger's, so the same sha is not re-checked.
    from agentflow_loop import inbox, state as st
    assert inbox.pending(s.inbox) == [] and not any(isinstance(c, dict) for c in calls)
    assert "review:R/Bad.md@abc123" in st.load(s.state_file).handled
    assert "precheck R/Bad.md: blocked - no commits beyond main" in s.log_file.read_text(encoding="utf-8")


def test_a_refused_block_keeps_the_trigger_for_claude(tmp_path, monkeypatch):
    s, calls = settings(tmp_path), []
    s.review = {"enabled": True}
    item = real_directive(tmp_path)
    from agentflow_loop import precheck
    monkeypatch.setattr(precheck, "collect",
                        lambda *a, **k: precheck.Verdict("block", "check failed (1)", []))
    deps = fake_deps([item], calls)
    deps.set_status = lambda *a, **k: {"error": "queue refused"}
    tick.run(s, NOW, deps=deps, notifier=Notes(), check_accounts=OK, check_ram=lambda s: (True, ""))
    assert any(isinstance(c, dict) and c.get("file") == "D.md" for c in calls)


# --- queue gates: Approved-but-held directives --------------------------------


def _held_directive(repo, name):
    directive = d(repo, name, "Approved")
    directive.depends_on = ["Dep.md"]
    return directive


def test_an_approved_directive_with_unmet_dependencies_is_held(tmp_path):
    """Approved-but-gated is a resting state, not an error: the tick skips it
    quietly and tries again next tick."""
    s, calls = settings(tmp_path), []
    deps = fake_deps([_held_directive("R", "Held.md")], calls)
    deps.unmet = lambda repo, file: ["Dep.md is Queued"]
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert out["held"] == ["R/Held.md"]
    assert out["dispatched"] == [] and out["errors"] == []
    assert not any(isinstance(c, tuple) and c[0] == "redispatch" for c in calls)


def test_a_held_directive_dispatches_and_notifies_once_the_gate_opens(tmp_path):
    s, notes, calls = settings(tmp_path), Notes(), []
    deps = fake_deps([_held_directive("R", "Held.md")], calls)
    deps.unmet = lambda repo, file: []
    out = tick.queue_maintenance(s, deps, NOW, 0, notify_fn=notes.notify)
    assert out["dispatched"] == ["R/Held.md"]
    assert "R: Held.md unblocked - dispatching" in notes.lines[0]


def test_a_held_directive_that_fails_dispatch_does_not_report_unblocked(tmp_path):
    s, notes, calls = settings(tmp_path), Notes(), []
    deps = fake_deps([_held_directive("R", "Held.md")], calls)
    deps.unmet = lambda repo, file: []
    deps.redispatch = lambda repo, file: {"error": "boom"}
    out = tick.queue_maintenance(s, deps, NOW, 0, notify_fn=notes.notify)
    assert out["dispatched"] == [] and notes.lines == []


def test_a_gate_that_cannot_be_evaluated_fails_closed(tmp_path):
    """A broken gate check must not silently dispatch gated work."""
    s, calls = settings(tmp_path), []
    deps = fake_deps([_held_directive("R", "Held.md")], calls)
    deps.unmet = lambda repo, file: 1 / 0
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert out["dispatched"] == []
    assert any("Held.md" in e and "gate" in e for e in out["errors"])


def test_an_ungated_approved_directive_never_asks_the_gate(tmp_path):
    s, calls = settings(tmp_path), []
    deps = fake_deps([d("R", "A.md", "Approved")], calls)
    deps.unmet = lambda repo, file: (_ for _ in ()).throw(AssertionError("gate called"))
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert out["dispatched"] == ["R/A.md"]


def test_a_held_directive_is_waiting_on_deps_not_robert(tmp_path):
    """The decisions digest shows a gated directive as waiting on its dependencies,
    not as something Robert must act on."""
    s = settings(tmp_path)
    s.state_dir.mkdir(parents=True)
    deps = fake_deps([_held_directive("R", "Held.md")], [])
    deps.unmet = lambda repo, file: ["Dep.md is Queued"]
    text = tick.decisions_text(s, deps=deps)
    assert "waiting on Dep.md" in text and "Held.md" in text


def test_the_decisions_digest_prefers_the_offline_gate(tmp_path):
    """decisions_text is advisory: when deps carries unmet_offline it answers
    and the fetching unmet is never called - 2026-11-16 measured `agentflow
    decisions` at 173s inside pending() on per-dep git fetches."""
    s = settings(tmp_path)
    s.state_dir.mkdir(parents=True)
    deps = fake_deps([_held_directive("R", "Held.md")], [])
    deps.unmet = lambda repo, file: (_ for _ in ()).throw(
        AssertionError("fetching gate called"))
    deps.unmet_offline = lambda repo, file: ["Dep.md is Queued"]
    text = tick.decisions_text(s, deps=deps)
    assert "waiting on Dep.md" in text and "Held.md" in text


def test_the_decisions_digest_falls_back_to_unmet_without_offline(tmp_path):
    """A deps namespace built before unmet_offline existed (tests, embedders)
    still gets the fetching gate - the advisory preference is additive."""
    s = settings(tmp_path)
    s.state_dir.mkdir(parents=True)
    deps = fake_deps([_held_directive("R", "Held.md")], [])
    deps.unmet = lambda repo, file: ["Dep.md is Queued"]
    text = tick.decisions_text(s, deps=deps)
    assert "waiting on Dep.md" in text and "Held.md" in text


# --- [queue] prefer: this install's dispatch-candidate order ------------------


def test_queue_prefer_reorders_approved_devin_candidates(tmp_path):
    """Two Approved devin directives compete; the install's [queue] prefer list
    dispatches the preferred repo's first. Ordering only — nothing is skipped."""
    s, calls = settings(tmp_path), []
    s.limits = Limits(max_concurrent_agents=4, max_wakes_per_day=2, min_free_ram_gb=4)
    deps = fake_deps([d("Docs", "A.md", "Approved"), d("Infra", "B.md", "Approved")], calls)
    deps.prefer = lambda: ("Infra",)
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert out["dispatched"] == ["Infra/B.md", "Docs/A.md"]


def test_queue_prefer_absent_keeps_the_queue_order(tmp_path):
    s, calls = settings(tmp_path), []
    s.limits = Limits(max_concurrent_agents=4, max_wakes_per_day=2, min_free_ram_gb=4)
    deps = fake_deps([d("Docs", "A.md", "Approved"), d("Infra", "B.md", "Approved")], calls)
    deps.prefer = lambda: ()
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert out["dispatched"] == ["Docs/A.md", "Infra/B.md"]


def test_queue_prefer_ties_keep_the_queue_order(tmp_path):
    """Ties break on the queue's own order: same-repo candidates and non-preferred
    repos all share one rank, and the sort is stable. Non-candidates (a claude
    assignment, non-Approved work) keep their slots entirely."""
    s, calls = settings(tmp_path), []
    s.limits = Limits(max_concurrent_agents=6, max_wakes_per_day=2, min_free_ram_gb=4)
    deps = fake_deps([
        d("Docs", "A.md", "Approved"),
        d("Infra", "B.md", "Approved"),
        d("Infra", "C.md", "Approved"),                    # tie with B: B first
        d("Other", "D.md", "Approved"),                    # not preferred: last tier
        d("Docs", "E.md", "Approved", assigned="claude"),  # not a devin candidate
    ], calls)
    deps.prefer = lambda: ("Infra",)
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert out["dispatched"] == ["Infra/B.md", "Infra/C.md", "Docs/A.md",
                                 "Other/D.md", "Docs/E.md"]


def test_queue_prefer_that_raises_falls_back_to_queue_order(tmp_path):
    """A broken prefer read must not stop the tick — ordering is a nicety, not
    a gate."""
    s, calls = settings(tmp_path), []
    s.limits = Limits(max_concurrent_agents=4, max_wakes_per_day=2, min_free_ram_gb=4)
    deps = fake_deps([d("Docs", "A.md", "Approved"), d("Infra", "B.md", "Approved")], calls)
    deps.prefer = lambda: (_ for _ in ()).throw(RuntimeError("config blew up"))
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert out["dispatched"] == ["Docs/A.md", "Infra/B.md"]


# --- [priority] the dispatch key sorts candidates before focus ------------------


def test_a_priority_override_jumps_the_dispatch_order(tmp_path):
    """An Approved directive carrying `Priority: urgent` dispatches ahead of an
    earlier-listed normal-band Approved directive - the sort runs before focus,
    so this holds with no focus configured at all."""
    s, calls = settings(tmp_path), []
    s.limits = Limits(max_concurrent_agents=4, max_wakes_per_day=2, min_free_ram_gb=4)
    urgent = d("Infra", "B.md", "Approved"); urgent.priority = "urgent"
    deps = fake_deps([d("Docs", "A.md", "Approved"), urgent], calls)
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert out["dispatched"] == ["Infra/B.md", "Docs/A.md"]


def test_within_a_band_the_most_unblocking_goes_first(tmp_path):
    """Same band: a directive another Approved names in its Depends on sorts
    ahead of one nothing waits on (dispatch_key's -unblocks_count leg). The
    gated row itself stays held - its gate cannot be evaluated without unmet."""
    s, calls = settings(tmp_path), []
    s.limits = Limits(max_concurrent_agents=4, max_wakes_per_day=2, min_free_ram_gb=4)
    gated = d("Docs", "Uses.md", "Approved"); gated.depends_on = ("Dep.md",)
    deps = fake_deps([d("Docs", "Plain.md", "Approved"), gated,
                      d("Docs", "Dep.md", "Approved")], calls)
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert out["dispatched"] == ["Docs/Dep.md", "Docs/Plain.md"]


def test_focus_partitions_first_and_priority_orders_within(tmp_path):
    """focus_order still partitions - the focused repo's items go first - but
    inside each partition the order is the band's now, not the listing's."""
    s, calls = settings(tmp_path), []
    s.limits = Limits(max_concurrent_agents=6, max_wakes_per_day=2, min_free_ram_gb=4)
    hot = d("Docs", "Hot.md", "Approved"); hot.priority = "urgent"
    other_urgent = d("Other", "O_U.md", "Approved"); other_urgent.priority = "urgent"
    deps = fake_deps([d("Docs", "Cold.md", "Approved"),     # focus repo, normal band
                      hot,                                  # focus repo, urgent
                      d("Other", "O_N.md", "Approved"),     # non-focus, normal
                      other_urgent],                        # non-focus, urgent
                     calls)
    out = tick.queue_maintenance(s, deps, NOW, 0, focus={"Docs"})
    assert out["dispatched"] == ["Docs/Hot.md", "Docs/Cold.md",
                                 "Other/O_U.md", "Other/O_N.md"]


def test_an_over_cap_review_pile_starves_generated_rows(tmp_path, monkeypatch):
    """queue_maintenance's candidate sort consults the wip Review-pile counters:
    a repo at/over its review_cap bands its Policy-stamped rows low, so the
    generated row falls behind a hand-written one it would otherwise outrank.
    (AgentFlow is a PRIORITY_REPO - its Policy rows band normal unstarved, and
    the generated row is listed first, so only the starve rule reorders it.)"""
    from agentflow_loop import wip
    s, calls = settings(tmp_path), []
    s.limits = Limits(max_concurrent_agents=4, max_wakes_per_day=2, min_free_ram_gb=4)
    generated = d("AgentFlow", "Gen.md", "Approved")
    generated.policy = "untested-module"
    hand = d("AgentFlow", "Hand.md", "Approved")     # no Policy row: band stays normal
    deps = fake_deps([generated, hand], calls)
    monkeypatch.setattr(wip, "counts",
                        lambda repo, root, seams=None, install_name="": (6, 0))
    monkeypatch.setattr(wip, "caps",
                        lambda repo, settings_, now, seams=None:
                        wip.Caps(2, None, "test", "test"))
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert out["dispatched"] == ["AgentFlow/Hand.md", "AgentFlow/Gen.md"]


def test_a_precheck_that_raises_leaves_the_trigger_for_claude(tmp_path, monkeypatch):
    s, calls = settings(tmp_path), []
    s.review = {"enabled": True}
    item = real_directive(tmp_path)
    from agentflow_loop import precheck

    def boom(*a, **k):
        raise RuntimeError("nope")

    monkeypatch.setattr(precheck, "collect", boom)
    tick.run(s, NOW, deps=fake_deps([item], calls), notifier=Notes(),
             check_accounts=OK, check_ram=lambda s: (True, ""))
    from agentflow_loop import inbox
    written = [inbox.read(p) for p in inbox.pending(s.done)]
    assert len(written) == 1 and "precheck" not in written[0]


def test_a_passing_precheck_attaches_its_facts_to_the_trigger(tmp_path, monkeypatch):
    s, calls = settings(tmp_path), []
    s.review = {"enabled": True}
    item = real_directive(tmp_path)
    from agentflow_loop import precheck
    monkeypatch.setattr(precheck, "collect",
                        lambda *a, **k: precheck.Verdict("pass", "", ["check passed: x"]))
    tick.run(s, NOW, deps=fake_deps([item], calls), notifier=Notes(),
             check_accounts=OK, check_ram=lambda s: (True, ""))
    from agentflow_loop import inbox
    written = [inbox.read(p) for p in inbox.pending(s.done)]
    assert len(written) == 1 and written[0]["precheck"] == ["check passed: x"]


def test_the_precheck_never_runs_when_disabled(tmp_path, monkeypatch):
    s, calls = settings(tmp_path), []
    s.review = {"enabled": False}
    item = real_directive(tmp_path)
    from agentflow_loop import precheck

    def seen(*a, **k):
        raise AssertionError("precheck collect/spawn ran while disabled")

    monkeypatch.setattr(precheck, "collect", seen)
    monkeypatch.setattr(precheck, "spawn", seen)
    tick.run(s, NOW, deps=fake_deps([item], calls), notifier=Notes(),
             check_accounts=OK, check_ram=lambda s: (True, ""))
    assert any(isinstance(c, dict) and c.get("file") == "D.md" for c in calls)


# --- detached precheck workers: the pulse never waits on a check ---------------
#
# The 2026-09-25 freeze: one inline precheck held tick.lock for its whole
# 30-minute timeout. Now _precheck_reviews only ever collects a finished
# worker's verdict, spawns a detached `agentflow precheck-run` worker, or
# leaves the trigger untouched for the next tick - never runs a check inline.


def _no_verdict(precheck, monkeypatch, **kw):
    """The precheck seams for 'the worker has not answered yet': collect finds
    nothing, and the worker counts default to none alive. kw overrides."""
    monkeypatch.setattr(precheck, "collect", kw.get("collect", lambda *a, **k: None))
    monkeypatch.setattr(precheck, "worker_running", kw.get("worker_running", lambda *a, **k: False))
    monkeypatch.setattr(precheck, "live_workers", kw.get("live_workers", lambda *a, **k: 0))
    monkeypatch.setattr(precheck, "spawn", kw.get("spawn", lambda *a, **k: True))


def test_a_slow_precheck_spawns_a_worker_and_the_tick_moves_on(tmp_path, monkeypatch):
    """No verdict yet: spawn the detached worker, write no trigger, mark nothing
    handled - the next tick collects the result. The check never runs inline."""
    s, calls = settings(tmp_path), []
    s.review = {"enabled": True}
    item = real_directive(tmp_path)
    from agentflow_loop import precheck
    spawned = []

    def boom(*a, **k):
        raise AssertionError("precheck.review ran inline")

    monkeypatch.setattr(precheck, "review", boom)
    _no_verdict(precheck, monkeypatch,
                spawn=lambda s_, trig, **k: spawned.append(trig["key"]) or True)
    tick.run(s, NOW, deps=fake_deps([item], calls), notifier=Notes(),
             check_accounts=OK, check_ram=lambda s: (True, ""))
    assert spawned == ["review:R/D.md@abc123"]
    assert not any(isinstance(c, dict) for c in calls)      # no trigger written
    assert "review:R/D.md@abc123" not in st.load(s.state_file).handled
    assert "precheck R/D.md: worker spawned" in s.log_file.read_text(encoding="utf-8")


def test_a_running_worker_leaves_the_trigger_for_the_next_tick(tmp_path, monkeypatch):
    s, calls = settings(tmp_path), []
    s.review = {"enabled": True}
    item = real_directive(tmp_path)
    from agentflow_loop import precheck
    _no_verdict(precheck, monkeypatch, worker_running=lambda *a, **k: True)
    tick.run(s, NOW, deps=fake_deps([item], calls), notifier=Notes(),
             check_accounts=OK, check_ram=lambda s: (True, ""))
    assert not any(isinstance(c, dict) for c in calls)
    assert "review:R/D.md@abc123" not in st.load(s.state_file).handled


def test_the_worker_cap_defers_a_spawn_to_the_next_tick(tmp_path, monkeypatch):
    """[review] max_workers (default 1): at the cap the trigger simply waits."""
    s, calls = settings(tmp_path), []
    s.review = {"enabled": True}
    item = real_directive(tmp_path)
    from agentflow_loop import precheck

    def spawn(*a, **k):
        raise AssertionError("spawned over the max_workers cap")

    _no_verdict(precheck, monkeypatch, live_workers=lambda *a, **k: 1, spawn=spawn)
    tick.run(s, NOW, deps=fake_deps([item], calls), notifier=Notes(),
             check_accounts=OK, check_ram=lambda s: (True, ""))
    assert not any(isinstance(c, dict) for c in calls)
    assert "review:R/D.md@abc123" not in st.load(s.state_file).handled


def test_a_worker_that_keeps_dying_leaves_the_review_to_claude(tmp_path, monkeypatch):
    """spawn() returns False once MAX_ATTEMPTS workers died verdictless - the
    trigger then reaches Claude with the failure noted, never silently dropped."""
    s, calls = settings(tmp_path), []
    s.review = {"enabled": True}
    item = real_directive(tmp_path)
    from agentflow_loop import precheck
    _no_verdict(precheck, monkeypatch, spawn=lambda *a, **k: False)
    tick.run(s, NOW, deps=fake_deps([item], calls), notifier=Notes(),
             check_accounts=OK, check_ram=lambda s: (True, ""))
    from agentflow_loop import inbox
    written = [inbox.read(p) for p in inbox.pending(s.done)]
    assert len(written) == 1
    assert written[0]["precheck"] == [f"precheck worker died {precheck.MAX_ATTEMPTS} times"]


def test_an_external_row_dispatches_before_an_eligible_harness_row(tmp_path):
    """External projects first: a person-approved AgentFlow row still waits
    behind the external Approved row (harness_rows.order)."""
    s, calls = settings(tmp_path), []
    s.limits = Limits(max_concurrent_agents=2, max_wakes_per_day=2,
                      min_free_ram_gb=4)
    harness_row = d("AgentFlow", "H.md", "Approved")
    harness_row.queue_log = (
        "2026-09-20 09:00 · robert-claude · Queued → Approved — go",)
    deps = fake_deps([harness_row, d("R", "E.md", "Approved")], calls)
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert out["dispatched"] == ["R/E.md", "AgentFlow/H.md"]


def test_a_machine_approved_harness_row_is_held(tmp_path):
    """backlog-policy's stamp is not a person's: the row is held, noted in
    held_reasons, and is neither written nor Blocked."""
    s, calls, writes = settings(tmp_path), [], []
    row = d("AgentFlow", "H.md", "Approved")
    row.queue_log = (
        "2026-09-20 09:00 · backlog-policy · Queued → Approved — policy",)
    deps = fake_deps([row], calls)
    deps.set_status = lambda *a, **k: writes.append(a) or {}
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert out["held"] == ["AgentFlow/H.md"]
    assert out["held_reasons"]["AgentFlow/H.md"] == \
        ["AgentFlow row held: not a blocker and not approved by a person"]
    assert writes == [] and out["dispatched"] == []
    assert not any(c[0] == "redispatch" for c in calls if isinstance(c, tuple))


def test_a_person_approved_or_urgent_harness_row_dispatches(tmp_path):
    s, calls = settings(tmp_path), []
    s.limits = Limits(max_concurrent_agents=2, max_wakes_per_day=2,
                      min_free_ram_gb=4)
    human = d("AgentFlow", "H.md", "Approved")
    human.queue_log = (
        "2026-09-20 09:00 · robert-claude · Queued → Approved — go",)
    urgent = d("AgentFlow", "U.md", "Approved")
    urgent.queue_log = (
        "2026-09-20 09:00 · backlog-policy · Queued → Approved — policy",)
    urgent.priority = "urgent"
    deps = fake_deps([human, urgent], calls)
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert out["dispatched"] == ["AgentFlow/U.md", "AgentFlow/H.md"]


def test_a_refused_sandbox_dispatch_blocks_once_and_stops(tmp_path):
    """`sandbox needs refused` cannot pass on retry: Blocked once, and the
    second pass does not redispatch the row again."""
    s, calls = settings(tmp_path), []
    row = d("R", "D.md", "Approved")
    deps = fake_deps([row], calls)
    deps.redispatch = lambda repo, file: {"error": "sandbox needs refused: Exec(git)"}
    writes = []
    def record(repo, file, new, old, **k):
        writes.append((new, old))
        row.queue_label = new
        return {}
    deps.set_status = record
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert out["blocked"] == ["R/D.md"] and writes == [("Blocked", "Approved")]
    second = tick.queue_maintenance(s, deps, NOW, 0)
    assert second["blocked"] == [] and writes == [("Blocked", "Approved")]


def test_an_admission_held_approval_is_retried_on_every_pass(tmp_path):
    """A dispatch the admission gate held is not dropped: the next flow pass
    asks again (the five held directives of 2026-09-25 sat because retrying
    only happened once). The hold reason is recorded for the beat report."""
    s, calls = settings(tmp_path), []
    seen = []
    deps = fake_deps([d("R", "Held.md", "Approved")], calls)
    deps.redispatch = lambda repo, file: seen.append((repo, file)) or {"held": ["no free slots"]}
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert out["held"] == ["R/Held.md"] and out["dispatched"] == []
    assert out["held_reasons"] == {"R/Held.md": ["no free slots"]}
    out = tick.queue_maintenance(s, deps, NOW + timedelta(minutes=5), 0)
    assert seen == [("R", "Held.md"), ("R", "Held.md")]        # retried, not skipped
    assert out["held"] == ["R/Held.md"]


# --- the auto-retry's two guards (2026-09-22) ---------------------------------


def test_a_stale_generic_death_is_not_auto_retried():
    """The tick retried a run that had died two days earlier. Past a few hours the
    world has moved on: the relaunch died on refusals within a minute."""
    stale = d("R", "Old.md", "Blocked")
    stale.queue_log = ("2026-09-20 08:37 · claude-heartbeat · In progress → Blocked — "
                   "run pid 24316 is gone and the directive never moved; started 2026-09-19T22:26:26",)
    assert tick._auto_retry_cause(stale, NOW) is None


def test_a_fresh_generic_death_is_still_auto_retried():
    d2 = d("R", "Fresh.md", "Blocked")
    stamp = (NOW - timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M")
    d2.queue_log = (f"{stamp} · agentflow-tick · In progress → Blocked — "
                    "run pid 12 is gone and the directive never moved; started x",)
    assert tick._auto_retry_cause(d2, NOW) == "run pid 12 is gone and the directive never moved"


# --- smart queue pacing: token bucket, AIMD, lanes, self-calibration ----------


def run_tick(s, ds, notes, calls, when=NOW, wake=0.0, budget=None):
    deps = fake_deps(ds, calls)
    kw = {"check_budget": budget} if budget is not None else {}
    return tick.run(s, when, deps=deps, notifier=notes, check_accounts=OK,
                    check_ram=lambda s_: (True, ""), wake_usage=usage(wake), **kw)


def test_the_bucket_admits_a_burst_then_refills_at_the_daily_rate(tmp_path):
    # 480/1440 = 1/3 minute per minute; burst 60 admits exactly 3 wakes at cost 20.
    s, notes, calls = settings(tmp_path), Notes(), []
    s.limits = Limits(1, 24, 4, max_wake_minutes_per_day=480, wake_burst_minutes=60,
                      wake_cost_minutes=20)
    out = run_tick(s, [d("R", f"A{i}.md", "Review", branch=f"a{i}") for i in range(6)],
                   notes, calls)
    assert out["written"] == 3
    # +30 min: +10 wake-minutes -> 10 < 20, still nothing.
    out = run_tick(s, [d("R", "B.md", "Review", branch="b")], notes, calls,
                   when=NOW + timedelta(minutes=30))
    assert out["written"] == 0
    # +60 total: the bucket has 20 again -> exactly one more wake.
    out = run_tick(s, [d("R", "C.md", "Review", branch="c")], notes, calls,
                   when=NOW + timedelta(minutes=60))
    assert out["written"] == 1


def test_the_bucket_clamps_at_burst_capacity(tmp_path):
    # Hours of idle must not hoard more than one burst.
    s, notes, calls = settings(tmp_path), Notes(), []
    s.limits = Limits(1, 24, 4, max_wake_minutes_per_day=480, wake_burst_minutes=60,
                      wake_cost_minutes=20)
    run_tick(s, [], notes, calls)                        # first sighting: bucket = 60
    out = run_tick(s, [d("R", f"A{i}.md", "Review", branch=f"a{i}") for i in range(8)],
                   notes, calls, when=NOW + timedelta(hours=10))
    assert out["written"] == 3                           # 60 capacity, not 60 + hours of refill


def test_an_empty_bucket_reports_a_pacing_wait_not_a_day_stop(tmp_path):
    s, notes, calls = settings(tmp_path), Notes(), []
    s.limits = Limits(1, 24, 4, max_wake_minutes_per_day=480, wake_burst_minutes=60,
                      wake_cost_minutes=20)
    run_tick(s, [d("R", f"A{i}.md", "Review", branch=f"a{i}") for i in range(6)], notes, calls)
    pacing = [line for line in notes.lines if "pacing" in line]
    assert len(pacing) == 1 and "next wake in ~" in pacing[0]
    assert not any("waits until tomorrow" in line for line in notes.lines)
    # Same depletion does not re-announce; the day is not over.
    run_tick(s, [d("R", "B.md", "Review", branch="b")], notes, calls,
             when=NOW + timedelta(minutes=30))
    assert sum("pacing" in line for line in notes.lines) == 1
    # Refill, not midnight, resumes the work.
    out = run_tick(s, [d("R", "C.md", "Review", branch="c")], notes, calls,
                   when=NOW + timedelta(minutes=60))
    assert out["written"] == 1


def test_inside_the_bucket_reserve_auto_wakes_yield(tmp_path):
    # The reserve applies to the bucket too: with the daily pool unconsumed, a
    # bucket under reserve still sends autos to the back of the line.
    s, notes, calls = settings(tmp_path), Notes(), []
    s.limits = Limits(1, 10, 4, max_wake_minutes_per_day=480, wake_burst_minutes=50,
                      wake_cost_minutes=20, wake_reserve_minutes=40)
    ds = [d("R", "Auto_Tidy.md", "Review", branch="a"), d("R", "Fix.md", "Review", branch="b")]
    out = run_tick(s, ds, notes, calls)                  # Fix (non-auto) spends 20 -> bucket 30 < 40
    assert out["written"] == 1
    assert [t["file"] for t in calls if isinstance(t, dict)] == ["Fix.md"]
    saved = st.load(s.state_file)
    assert not any("Auto_Tidy" in k for k in saved.handled)


def test_lanes_order_non_auto_then_focus_auto_then_other_auto(tmp_path):
    found = [{"file": "Auto_G.md", "repo": "G"}, {"file": "Fix_G.md", "repo": "G"},
             {"file": "Auto_F.md", "repo": "F"}, {"file": "Q_F.md", "repo": "F"},
             {"file": "Triage_R.md", "repo": "R"}]
    ordered = tick._lane_order(found, {"f"})
    assert [t["file"] for t in ordered] == ["Q_F.md", "Fix_G.md", "Triage_R.md",
                                           "Auto_F.md", "Auto_G.md"]


def test_lanes_spend_the_cap_on_sanctioned_work_first(tmp_path):
    s, notes, calls = settings(tmp_path), Notes(), []
    s.limits = Limits(1, 2, 4, max_wake_minutes_per_day=480)
    s.board_file, s.board_daily_at = board_file(tmp_path, focus="R"), "23:59"   # repo R focused
    ds = [d("G", "Auto_G.md", "Review", branch="a"), d("R", "Auto_F.md", "Review", branch="b"),
          d("G", "Fix_G.md", "Review", branch="c")]
    out = run_tick(s, ds, notes, calls)
    assert out["written"] == 2
    written = sorted(inbox.read(p)["file"] for p in inbox.pending(s.done))
    assert written == ["Auto_F.md", "Fix_G.md"]          # non-auto, then focus auto


def test_with_no_wake_burst_the_flat_cliff_is_unchanged(tmp_path):
    # Opt-out regression: burst unset -> bucket as big as the day; the count
    # backstop trips before the bucket and the notice is the day-stop, not pacing.
    s, notes, calls = settings(tmp_path), Notes(), []
    s.limits = Limits(1, 10, 4, max_wake_minutes_per_day=480)   # no wake_burst_minutes
    ds = [d("R", f"D{i}.md", "Review", branch=f"b{i}") for i in range(12)]
    out = run_tick(s, ds, notes, calls)
    assert out["written"] == 10                           # the count backstop, as before
    caps = [line for line in notes.lines if "cap" in line]
    assert len(caps) == 1 and "waits until tomorrow" in caps[0]
    assert not any("pacing" in line for line in notes.lines)


def devin_limit_picture(minutes=300.0, runs=5, ok=False, limit_source="error"):
    return {"agents": [{"agent": "devin", "ok": ok, "reason": "devin limit hit",
                        "back_at": None, "minutes_today": minutes, "runs_today": runs,
                        "limit_source": limit_source}]}


# --- dispatch feedback: what counts as a run failure for the breaker --------
# The 2026-10-13 bug: _blocked_run_failures (then _refused_run_failures) counted every "dispatch refused"
# line (~10 routine refusals per pass re-armed the 3-strike breaker forever).
# A refusal is a row that never launched; only a dead launched run counts.


def _pacing_state():
    return SimpleNamespace(fail_streak=0, cooldown_until="", rate_factor=1.0)


def _maint(blocked=(), dispatched=(), surfaced=(), errors=()):
    return {"blocked": list(blocked), "dispatched": list(dispatched),
            "surfaced": list(surfaced), "errors": list(errors)}


def test_a_pass_of_refusals_does_not_feed_the_fail_streak(tmp_path):
    from agentflow_loop.pulse_steps import pacing as pulse_pacing
    s, state = settings(tmp_path), _pacing_state()
    maint = _maint(errors=[f"R/D{i}.md: dispatch refused: lint" for i in range(10)])
    for _ in range(3):                                   # three full refusal passes
        assert pulse_pacing.dispatch_feedback(state, maint, NOW, s) is True
    assert state.fail_streak == 0
    assert not state.cooldown_until                      # breaker stays closed


def test_three_dead_launched_runs_open_the_breaker(tmp_path):
    from agentflow_loop.pulse_steps import pacing as pulse_pacing
    s, state = settings(tmp_path), _pacing_state()
    maint = _maint(blocked=["R/A.md"])
    for _ in range(3):
        assert pulse_pacing.dispatch_feedback(state, maint, NOW, s) is False
    assert state.cooldown_until                          # breaker armed
    assert state.fail_streak == 0                        # reset after arming


def test_a_self_blocked_or_delivered_run_counts_as_nothing(tmp_path):
    """A row that self-Blocked (dependency stand-down) never reaches maint's
    blocked list, and a dead run whose branch merged lands in surfaced -
    neither may feed the streak."""
    from agentflow_loop.pulse_steps import pacing as pulse_pacing
    s, state = settings(tmp_path), _pacing_state()
    maint = _maint(surfaced=["R/B.md"],
                   errors=["R/C.md: dispatch refused: unknown agent"])
    assert pulse_pacing.dispatch_feedback(state, maint, NOW, s) is True
    assert state.fail_streak == 0


def test_a_dispatch_breaks_the_streak(tmp_path):
    from agentflow_loop.pulse_steps import pacing as pulse_pacing
    s, state = settings(tmp_path), _pacing_state()
    state.fail_streak = 2
    pulse_pacing.dispatch_feedback(state, _maint(dispatched=["R/OK.md"]), NOW, s)
    assert state.fail_streak == 0
    assert not state.cooldown_until


def test_a_new_devin_limit_halves_the_rate_and_calibrates(tmp_path):
    s, notes, calls = settings(tmp_path), Notes(), []
    s.budget = {"max_minutes_per_day": 900}
    s.limits = Limits(1, 24, 4, max_wake_minutes_per_day=480)
    pic = devin_limit_picture()
    run_tick(s, [], notes, calls, budget=lambda s_, now: pic)
    saved = st.load(s.state_file)
    assert saved.rate_factor == 0.5
    assert saved.observed_capacity == {"at": NOW.isoformat(), "minutes": 300.0,
                                       "runs": 5, "source": "error"}
    # The same lingering limit is one event, not a halving per tick.
    run_tick(s, [], notes, calls, when=NOW + timedelta(minutes=30),
             budget=lambda s_, now: pic)
    assert st.load(s.state_file).rate_factor == 0.5
    # Recovery clears the mark; the NEXT limit - even identical - counts again.
    ok_pic = {"agents": [{"agent": "devin", "ok": True, "reason": "within ceilings",
                          "back_at": None}]}
    run_tick(s, [], notes, calls, when=NOW + timedelta(hours=1),
             budget=lambda s_, now: ok_pic)
    run_tick(s, [], notes, calls, when=NOW + timedelta(hours=2),
             budget=lambda s_, now: pic)
    assert st.load(s.state_file).rate_factor == 0.25


def test_a_devin_limit_with_no_genuine_source_halves_the_rate_but_does_not_calibrate(tmp_path):
    s, notes, calls = settings(tmp_path), Notes(), []
    s.budget = {"max_minutes_per_day": 900}
    pic = devin_limit_picture(limit_source="")      # e.g. a bare devin.py run-log tail match
    run_tick(s, [], notes, calls, budget=lambda s_, now: pic)
    saved = st.load(s.state_file)
    assert saved.rate_factor == 0.5                 # pause/backoff still fires
    assert saved.observed_capacity == {}             # but the week-long record does not


def test_a_claude_limit_also_halves_the_rate(tmp_path):
    s, notes, calls = settings(tmp_path), Notes(), []
    s.budget = {"max_minutes_per_day": 900}
    pic = {"agents": [{"agent": "claude", "ok": False, "reason": "session limit hit",
                       "back_at": None}]}
    run_tick(s, [], notes, calls, budget=lambda s_, now: pic)
    saved = st.load(s.state_file)
    assert saved.rate_factor == 0.5 and saved.observed_capacity == {}


def test_observed_capacity_tightens_the_wake_ceiling(tmp_path):
    s, notes, calls = settings(tmp_path), Notes(), []
    s.budget = {"max_minutes_per_day": 900}
    s.limits = Limits(1, 24, 4, max_wake_minutes_per_day=600)
    pic = devin_limit_picture(minutes=300.0)
    run_tick(s, [], notes, calls, budget=lambda s_, now: pic)
    # Effective ceiling is now min(600 configured, 300 observed): 310 used trips it.
    ds = [d("R", "A.md", "Review", branch="a")]
    out = run_tick(s, ds, notes, calls, when=NOW + timedelta(minutes=30), wake=310.0,
                   budget=lambda s_, now: pic)
    assert out["written"] == 0
    caps = [line for line in notes.lines if "cap" in line]
    assert len(caps) == 1 and "310 of 300 wake-minutes" in caps[0]


def test_a_run_dying_on_a_limit_halves_the_rate(tmp_path):
    s, notes, calls = settings(tmp_path), Notes(), []
    s.limits = Limits(1, 24, 4, max_wake_minutes_per_day=480, wake_burst_minutes=120)
    ds = [d("R", "A.md", "Review", branch="a")]
    deps = fake_deps(ds, calls)
    deps.run_headless = lambda trig: (None, "usage limit reached")
    tick.run(s, NOW, deps=deps, notifier=notes, check_accounts=OK,
             check_ram=lambda s_: (True, ""), wake_usage=usage(0.0))
    saved = st.load(s.state_file)
    assert saved.rate_factor == 0.5 and saved.fail_streak == 1


def test_three_consecutive_failures_open_the_circuit_breaker(tmp_path):
    s, notes, calls = settings(tmp_path), Notes(), []
    s.limits = Limits(1, 24, 4, max_wake_minutes_per_day=480, wake_burst_minutes=120)
    ds = [d("R", f"A{i}.md", "Review", branch=f"a{i}") for i in range(3)]
    deps = fake_deps(ds, calls)
    deps.run_headless = lambda trig: (None, "rambling prose with no json")   # "unparsed"
    tick.run(s, NOW, deps=deps, notifier=notes, check_accounts=OK,
             check_ram=lambda s_: (True, ""), wake_usage=usage(0.0))
    saved = st.load(s.state_file)
    assert saved.rate_factor == 0.5                        # one halve for the streak
    assert saved.fail_streak == 0                          # consumed by the breaker
    until = datetime.fromisoformat(saved.cooldown_until)
    assert until == NOW + timedelta(minutes=60)
    # While cooling down no new wakes are written, even with a full bucket.
    out = run_tick(s, [d("R", "B.md", "Review", branch="b")], notes, calls,
                   when=NOW + timedelta(minutes=30))
    assert out["written"] == 0
    # The breaker expires on schedule, not at midnight.
    out = run_tick(s, [d("R", "C.md", "Review", branch="c")], notes, calls,
                   when=NOW + timedelta(minutes=61))
    assert out["written"] == 1


def test_clean_ticks_recover_the_rate_additively(tmp_path):
    s, notes, calls = settings(tmp_path), Notes(), []
    s.limits = Limits(1, 24, 4, max_wake_minutes_per_day=480)
    s.state_dir.mkdir(parents=True)
    st.save(st.State(day=NOW.strftime("%Y-%m-%d"), rate_factor=0.5, fail_streak=1,
                     wake_bucket=480.0, bucket_at=NOW.isoformat()), s.state_file)
    trig = inbox.new_trigger("review", NOW, "review:R/X.md@abc", True, repo="R", file="X.md",
                             branch="b", sha="abc")
    inbox.write(trig, s.inbox)
    run_tick(s, [], notes, calls)                          # one ok headless run
    saved = st.load(s.state_file)
    assert saved.rate_factor == 0.6 and saved.fail_streak == 0
    # And a failed tick does not count as clean.
    st.save(st.State(day=NOW.strftime("%Y-%m-%d"), rate_factor=0.5,
                     wake_bucket=480.0, bucket_at=NOW.isoformat()), s.state_file)
    deps = fake_deps([], calls)
    deps.run_headless = lambda trig: (None, "timed out after 600s")
    trig2 = inbox.new_trigger("review", NOW, "review:R/Y.md@def", True, repo="R", file="Y.md",
                              branch="b", sha="def")
    inbox.write(trig2, s.inbox)
    tick.run(s, NOW, deps=deps, notifier=notes, check_accounts=OK,
             check_ram=lambda s_: (True, ""), wake_usage=usage(0.0))
    assert st.load(s.state_file).rate_factor == 0.5


def test_the_rate_factor_resets_at_day_roll(tmp_path):
    s = st.State(day="2026-09-20", wakes=9, rate_factor=0.25, fail_streak=2,
                 cooldown_until="2026-09-20T23:00:00", pace_notified=True,
                 wake_bucket=30.0)
    st.roll_day(s, NOW)
    assert s.rate_factor == 1.0 and s.fail_streak == 0
    assert s.cooldown_until == "" and s.pace_notified is False
    assert s.wake_bucket == 30.0                           # the bucket carries over


def test_a_branch_with_commits_is_not_auto_retried():
    """Finished work belongs in Review for a human, not under a second run that
    may redo or contradict it (Shared_UI_Wave1 had three commits)."""
    d3 = d("R", "Work.md", "Blocked")
    stamp = (NOW - timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M")
    d3.queue_log = (f"{stamp} · agentflow-tick · In progress → Blocked — "
                    "run pid 12 is gone and the directive never moved; started x",)
    d3.queue_branch = "directive/r-work"
    assert tick._auto_retry_cause(d3, NOW, lambda repo, branch: True) is None
    assert tick._auto_retry_cause(d3, NOW, lambda repo, branch: False) is not None


def test_an_approved_claude_cloud_row_is_left_for_the_cloud(tmp_path):
    """No runner launches claude-cloud: the tick neither dispatches its Approved row
    nor logs a refusal for it every beat - the cloud claims it itself."""
    s, calls = settings(tmp_path), []
    deps = fake_deps([d("R", "Cloud.md", "Approved", assigned="claude-cloud")], calls)
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert out["dispatched"] == [] and out["errors"] == []
    assert not any(isinstance(c, tuple) and c[0] == "redispatch" for c in calls)


# --- host-scoped Approved rows: the deferred-approve landing ------------------


def test_an_approved_row_scoped_to_this_install_is_dispatched(tmp_path):
    """A directive approved on the sibling install for THIS one pulls in as
    Approved + devin-tower; this install's tick dispatches it - the deferred
    launch is exactly the tick's job."""
    s, calls = settings(tmp_path), []
    s.name = "tower-b"
    deps = fake_deps([d("R", "Scoped.md", "Approved", assigned="devin-tower")], calls)
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert out["dispatched"] == ["R/Scoped.md"] and out["errors"] == []
    assert ("redispatch", "R", "Scoped.md") in calls


def test_an_approved_row_scoped_to_a_sibling_is_skipped_quietly(tmp_path):
    """The other half of a deferred approval: on the install it does NOT name,
    the Approved row is queue state, not work - no redispatch call and no
    per-tick refusal error. redispatch itself still refuses if asked."""
    s, calls = settings(tmp_path), []
    s.name = "personal-laptop"
    deps = fake_deps([d("R", "Scoped.md", "Approved", assigned="devin-tower")], calls)
    deps.redispatch = lambda repo, file: calls.append(("redispatch", repo, file)) or \
        {"error": "devin-tower must be approved from that install"}
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert out["dispatched"] == [] and out["errors"] == []
    assert not any(isinstance(c, tuple) and c[0] == "redispatch" for c in calls)


def test_an_approved_scoped_row_defers_on_an_unconfigured_install(tmp_path):
    """settings.name = "" matches no host scope, same as the queue's
    INSTALL_NAME failing closed: the row waits for its named install."""
    s, calls = settings(tmp_path), []
    s.name = ""
    deps = fake_deps([d("R", "Scoped.md", "Approved", assigned="devin-laptop")], calls)
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert out["dispatched"] == [] and out["errors"] == []
    assert not any(isinstance(c, tuple) and c[0] == "redispatch" for c in calls)


# --- [queue] failover hook (Overseer_Failover_Directive, spec 4.E) ------------


def test_failover_beat_runs_only_when_queue_failover_is_set(tmp_path, monkeypatch):
    """Absent or false `[queue] failover` never imports agentflow_loop.failover,
    so beat() can never fire - presence reads stay off unless an install asks.
    With it set, beat() runs once per tick (the module seeded as a fake)."""
    import sys
    import agentflow_loop
    monkeypatch.delattr(agentflow_loop, "failover", raising=False)
    monkeypatch.delitem(sys.modules, "agentflow_loop.failover", raising=False)
    s, notes, calls = settings(tmp_path), Notes(), []
    run_tick(s, [], notes, calls)                                # no .queue at all
    s.queue = {"failover": False}
    run_tick(s, [], notes, calls)
    assert "agentflow_loop.failover" not in sys.modules
    assert not hasattr(agentflow_loop, "failover")
    beats = []
    fake = SimpleNamespace(beat=lambda settings, **kw: beats.append(settings))
    monkeypatch.setitem(sys.modules, "agentflow_loop.failover", fake)
    s.queue = {"failover": True}
    run_tick(s, [], notes, calls)
    assert beats == [s]


# --- the verify lane's two opt-ins (docs/VERIFY.md) ---------------------------------


def _lane_spies(monkeypatch):
    """The lane is spawned detached, never run in-tick: spy on the spawn and make
    any in-process suite or review a hard failure."""
    from agentflow_loop import lane_spawn, review_step, verify_lane
    spawned = []
    monkeypatch.setattr(lane_spawn, "spawn",
                        lambda settings, *, review, **kw: spawned.append((settings, review)) or True)

    def _inline(*a, **k):
        raise AssertionError("lane work ran inside the tick (under tick.lock)")
    monkeypatch.setattr(verify_lane, "run_one", _inline)
    monkeypatch.setattr(review_step, "run_one", _inline)
    return spawned


def test_accept_requests_spawns_the_verify_lane_detached(tmp_path, monkeypatch):
    """[verify] accept_requests=true alone (no [verify_lane] enabled) puts the
    shared request ledger on the lane; the tick only spawns the worker (no
    review) and never runs the suite itself."""
    s, calls = settings(tmp_path), []
    s.verify = {"accept_requests": True}
    spawned = _lane_spies(monkeypatch)
    tick.run(s, NOW, deps=fake_deps([], calls), notifier=Notes(), check_accounts=OK,
             check_ram=lambda s_: (True, ""))
    assert spawned == [(s, False)]


def test_verify_lane_enabled_spawns_the_lane_once_per_tick(tmp_path, monkeypatch):
    s, calls = settings(tmp_path), []
    s.verify_lane = {"enabled": True}
    spawned = _lane_spies(monkeypatch)
    tick.run(s, NOW, deps=fake_deps([], calls), notifier=Notes(), check_accounts=OK,
             check_ram=lambda s_: (True, ""))
    assert spawned == [(s, False)]


def test_the_lane_stays_off_without_either_opt_in(tmp_path, monkeypatch):
    s, calls = settings(tmp_path), []
    spawned = _lane_spies(monkeypatch)
    tick.run(s, NOW, deps=fake_deps([], calls), notifier=Notes(), check_accounts=OK,
             check_ram=lambda s_: (True, ""))
    assert spawned == []


def test_a_lane_spawn_failure_is_a_log_line_not_a_lost_tick(tmp_path, monkeypatch):
    from agentflow_loop import lane_spawn
    s, notes, calls = settings(tmp_path), Notes(), []
    s.verify_lane = {"enabled": True}

    def boom(*a, **k):
        raise OSError("no pythonw")
    monkeypatch.setattr(lane_spawn, "spawn", boom)
    run_tick(s, [], notes, calls)                       # must not raise


# --- [verify_lane] review hook (auto verify + merge, design B) ----------------


def test_review_flag_off_asks_for_no_review_worker(tmp_path, monkeypatch):
    """Absent or false `[verify_lane] review` spawns the lane without --review
    - the reviewer stays opt-in."""
    s, notes, calls = settings(tmp_path), Notes(), []
    spawned = _lane_spies(monkeypatch)
    for cfg in ({"enabled": True, "review": False}, {"enabled": True}):
        s.verify_lane = cfg
        run_tick(s, [], notes, calls)
    assert [r for _, r in spawned] == [False, False]


def test_review_flag_on_asks_the_worker_for_the_review_step(tmp_path, monkeypatch):
    """[verify_lane] review = true: the one detached worker is asked to run the
    review step after its verify pass; the tick runs neither. enabled = false
    gates both."""
    s, notes, calls = settings(tmp_path), Notes(), []
    spawned = _lane_spies(monkeypatch)
    s.verify_lane = {"enabled": True, "review": True}
    run_tick(s, [], notes, calls)
    assert spawned == [(s, True)]
    s.verify_lane = {"enabled": False, "review": True}
    spawned.clear()
    run_tick(s, [], notes, calls)
    assert spawned == []


# --- refused-call ledger calls beside each dead-run diagnosis -----------------


def test_the_in_progress_dead_run_branch_records_the_refusals(tmp_path, monkeypatch):
    """The ledger call sits beside the In-progress dead run's diagnose_run so a
    refusal-dead run's calls are durable even when the note can't name them."""
    from agentflow_loop import refusals
    calls = []
    monkeypatch.setattr(refusals, "record",
                        lambda repo, file, log: calls.append((repo, file, log)) or 0)
    s, trig = settings(tmp_path), []
    mine = tmp_path / "R_A_md_devin_1.log"
    mine.write_text("gone\n", encoding="utf-8")
    old = NOW.timestamp() - 3600
    import os
    os.utime(mine, (old, old))
    deps = fake_deps([d("R", "A.md", "In progress")], trig)
    deps.last_runs = lambda: {("r", "a.md"): {"pid": 1, "log": str(mine), "started": "s"}}
    deps.pid_alive = lambda pid: False
    deps.diagnose_run = lambda repo, file, path: "refused: exec a: Rejected"
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert out["blocked"] == ["R/A.md"]
    assert calls == [("R", "A.md", str(mine))]


def test_the_approved_dead_dispatch_branch_records_the_refusals(tmp_path, monkeypatch):
    """The same call beside the Approved dead-dispatch branch's diagnose_run."""
    from agentflow_loop import refusals
    calls = []
    monkeypatch.setattr(refusals, "record",
                        lambda repo, file, log: calls.append((repo, file, log)) or 0)
    s, trig = settings(tmp_path), []
    deps = fake_deps([d("R", "Dead.md", "Approved")], trig)
    deps.last_runs = lambda: {("r", "dead.md"): {"pid": 1, "log": "run.log",
                                                 "started": "s"}}
    deps.pid_alive = lambda pid: False
    deps.branch_has_commits = lambda repo, branch: False
    deps.diagnose_run = lambda repo, file, path: "refused: exec a: Rejected"
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert out["blocked"] == ["R/Dead.md"]
    assert calls == [("R", "Dead.md", "run.log")]


# --- queue bookkeeping seam (Queue_Bookkeeping_Tick_Directive) ----------------


def test_bookkeeping_flags_off_mean_zero_calls(tmp_path):
    """Every [queue] bookkeeping flag off: the sweep runs and calls nothing -
    no fetch, no evidence read, no queue verb. The row below qualifies for all
    three steps, so the flags - not the sweep's absence - are what zeroes the
    calls, and the result dict merges in as all-empty."""
    s, calls = settings(tmp_path), []
    row = d("R", "T.md", "Blocked")
    row.queue_log = ("2026-10-06 08:30 · dispatcher · In progress → Blocked — "
                     "uv sync --frozen exited 1: supports. (os error 1142); "
                     "started x",)
    deps = fake_deps([row], calls)
    writes = []
    deps.set_status = lambda *a, **k: writes.append(("set_status", a, k)) or {}
    deps.service = SimpleNamespace(
        mark_done=lambda repo, file, **k: writes.append(("mark_done", repo, file)) or {})
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert writes == []
    assert out["bookkeeping"] == {"done": [], "reviewed": [], "requeued": [],
                                "escalate": [], "never_diverged": [],
                                "planned": [], "skipped": [],
                                "refused": [], "promoted": [], "held": [],
                                "errors": []}


# --- ownership sweep (Ownership_Lease_Expiry_Directive) ------------------------


def test_ownership_sweep_wired_in_queue_step(tmp_path):
    """The queue step calls the sweep beside bookkeeping and merges its result
    under out["ownership"]: the flag on with the dry-run default plans the
    reassign of a gone actor's row and writes nothing."""
    s = settings(tmp_path)
    s.queue = {"ownership_sweep": True, "ownership_sweep_dry_run": True}
    deps = fake_deps([d("R", "A.md", "Queued", assigned="claude-cloud")], [])
    writes = []
    deps.set_status = lambda *a, **k: writes.append((a, k)) or {}
    out = tick.queue_maintenance(s, deps, NOW, 0)
    own = out.get("ownership") or {}
    assert writes == []
    assert any("would reassign to robert: R/A.md" in line
               for line in own.get("planned", []))


def test_ownership_flag_off_merges_an_empty_result(tmp_path):
    # No [queue] ownership keys: the sweep still merges its all-empty dict so
    # the key is always there for the beat report to read.
    s = settings(tmp_path)
    deps = fake_deps([d("R", "A.md", "Queued", assigned="claude-cloud")], [])
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert out["ownership"] == {"planned": [], "released": [], "reassigned": [],
                              "skipped": [], "refused": [], "errors": [],
                              "unsafe": []}
