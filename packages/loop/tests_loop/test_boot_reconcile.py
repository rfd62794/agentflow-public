"""boot_reconcile: stale `running` Devin records -> `lost-at-boot` (D2).

The 2026-10-10 shutdown left two Devin records in `running` forever - the OS
took every detached helper (watcher, exitwatch, sampler) with it and nothing
was left to flip the state. boot_reconcile.run marks them `lost-at-boot`,
appends the `[lost-at-boot] host restarted` marker the death classifier reads
as a transient death, and checkpoints a recent run's worktree WIP through the
same seams dead_run_wip tests fake. Everything here is hermetic: a fake pid
table, fake git and tmp_path stores - never the real state dir.
"""

import ast
import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import boot_reconcile

NOW = datetime(2026, 10, 10, 11, 15)
#: The genuine-reboot shape: the host booted after the run's last activity,
#: so the boot can have killed it. A boot BEFORE last_activity is the G10
#: mislabel case - it must refuse the mark.
BOOT = NOW - timedelta(hours=1)
STARTED = (NOW - timedelta(hours=2)).isoformat(timespec="seconds")


def _settings(tmp_path):
    sd = tmp_path / "state"
    return SimpleNamespace(state_dir=sd, workspace=tmp_path / "ws",
                           log_file=sd / "agentflow.log")


def _devin_store(tmp_path, monkeypatch):
    """The devin run-record store and the queue runs.jsonl, both under tmp."""
    from devin_cli_mcp import config as devin_config
    from directive_queue_mcp import config as queue_config
    monkeypatch.setattr(devin_config, "RUNS_DIR", tmp_path / "devin-runs")
    monkeypatch.setattr(devin_config, "LOGS_DIR", tmp_path / "devin-logs")
    monkeypatch.setattr(queue_config, "DISPATCH_LOG_DIR", tmp_path / "dispatch-logs")


def _record(tmp_path, **over):
    from devin_cli_mcp import runs as devin_runs
    fields = dict(session_id="s1", repo="R", directive="D.md",
                  worktree=str(tmp_path), branch="directive/r-d", model=None,
                  pid=4321, started=STARTED, state="running",
                  last_activity=STARTED)
    fields.update(over)
    record = devin_runs.RunRecord(**fields)
    devin_runs.save(record)
    return record


def _dispatch_log(tmp_path):
    """A dispatch log that stopped writing when its run died - stale to NOW."""
    log = tmp_path / "dispatch.log"
    log.write_text("ran a while then went quiet\n", encoding="utf-8")
    stale = (NOW - timedelta(hours=2)).timestamp()
    os.utime(log, (stale, stale))
    return log


def _seams(tmp_path, *, pid_alive=False, log=None, wt_root=None, git=None,
           push=None, pid_calls=None, boot=BOOT):
    """The liveness reads plus dead_run_wip's git trio, all fake."""
    def pid_check(pid):
        if pid_calls is not None:
            pid_calls.append(("pid_check", pid))
        return pid_alive

    def proc_started(pid):
        if pid_calls is not None:
            pid_calls.append(("proc_started", pid))
        return (NOW - timedelta(hours=2)).timestamp()

    return SimpleNamespace(
        pid_check=pid_check, proc_started_of=proc_started,
        last_runs=lambda: {("r", "d.md"): {"log": str(log)}} if log else {},
        boot_time=lambda now: boot,
        worktrees_root=lambda: wt_root or tmp_path / "wt-root",
        git=git or (lambda repo, *a: (0, "")),
        push=push or (lambda repo, url, refspec, gh_user=None: (True, "")))


def test_marks_a_running_record_whose_pid_is_gone(tmp_path, monkeypatch):
    """The shutdown shape: `running` record, dead pid, silent logs -> the
    record flips to lost-at-boot, the note names trigger and last activity,
    and the dispatch log gains the classifier's marker line."""
    _devin_store(tmp_path, monkeypatch)
    log = _dispatch_log(tmp_path)
    record = _record(tmp_path)

    out = boot_reconcile.run(_settings(tmp_path), "lock-takeover", NOW,
                             _seams(tmp_path, log=log))

    from devin_cli_mcp import runs as devin_runs
    saved = devin_runs.load("s1")
    assert out["marked"] == ["s1"] and saved.state == "lost-at-boot"
    assert "host shutdown/reboot" in saved.note
    assert "lock-takeover" in saved.note
    assert record.last_activity in saved.note
    assert "[lost-at-boot] host restarted; run s1 pid 4321 gone" in \
        log.read_text(encoding="utf-8")


def test_leaves_a_running_record_with_a_live_pid_alone(tmp_path, monkeypatch):
    _devin_store(tmp_path, monkeypatch)
    log = _dispatch_log(tmp_path)
    _record(tmp_path)

    out = boot_reconcile.run(_settings(tmp_path), "up", NOW,
                             _seams(tmp_path, pid_alive=True, log=log))

    from devin_cli_mcp import runs as devin_runs
    assert out["marked"] == [] and devin_runs.load("s1").state == "running"
    assert "lost-at-boot" not in log.read_text(encoding="utf-8")


def test_a_boot_before_the_last_activity_refuses_the_class(tmp_path, monkeypatch):
    """The G10 mislabel: a lock takeover on a machine that never rebooted -
    the last boot predates the run's last activity, so "host shutdown/reboot"
    cannot be the cause. The record stays `running` for the watcher's own
    dead-pid verdict, no marker is appended to its dispatch log, and the
    refusal lands in the audit row's `skipped` list."""
    _devin_store(tmp_path, monkeypatch)
    log = _dispatch_log(tmp_path)
    _record(tmp_path)
    boot = NOW - timedelta(hours=3)
    sm = _seams(tmp_path, log=log, boot=boot)

    out = boot_reconcile.run(_settings(tmp_path), "lock-takeover", NOW, sm)

    from devin_cli_mcp import runs as devin_runs
    assert out["marked"] == [] and devin_runs.load("s1").state == "running"
    assert "lost-at-boot" not in log.read_text(encoding="utf-8")
    assert out["skipped"] == [
        {"session": "s1", "boot": boot.isoformat(timespec="seconds"),
         "last_activity": STARTED}]


def test_second_run_marks_nothing(tmp_path, monkeypatch):
    """Idempotent: the first pass flips the state, the second finds no stale
    `running` record and marks nothing."""
    _devin_store(tmp_path, monkeypatch)
    _record(tmp_path)
    st = _settings(tmp_path)

    first = boot_reconcile.run(st, "lock-takeover", NOW, _seams(tmp_path))
    second = boot_reconcile.run(st, "up", NOW, _seams(tmp_path))

    assert first["marked"] == ["s1"] and second["marked"] == []
    assert second["checkpointed"] == [] and second["errors"] == []


def test_checkpoints_wip_on_the_directive_branch_when_recent(tmp_path, monkeypatch):
    """A run started inside 24h gets dead_run_wip.checkpoint: the fake git
    records a WIP commit and a push of the directive branch plus the wip ref.
    A record started 3 days ago is marked but not checkpointed."""
    _devin_store(tmp_path, monkeypatch)
    log = _dispatch_log(tmp_path)
    _record(tmp_path, session_id="recent")
    _record(tmp_path, session_id="old", pid=5555,
            started=(NOW - timedelta(days=3)).isoformat(timespec="seconds"),
            last_activity=(NOW - timedelta(days=3)).isoformat(timespec="seconds"))
    wt_root = tmp_path / "wt-root"
    (wt_root / "R--r-d").mkdir(parents=True)
    git_calls, pushes = [], []

    def git(repo, *args):
        git_calls.append(args)
        if args[:1] == ("status",):
            return 0, " M work.txt\n"
        if args[:1] == ("rev-parse",):
            return 0, "abc123def456\n"
        if args[:1] == ("ls-remote",):
            return 0, "abc123\trefs/heads/directive/r-d\n"
        return 0, ""

    sm = _seams(tmp_path, log=log, wt_root=wt_root, git=git,
                push=lambda *a: pushes.append(a) or (True, ""))
    out = boot_reconcile.run(_settings(tmp_path), "up", NOW, sm)

    assert set(out["marked"]) == {"recent", "old"}, out
    assert ("commit", "-m", "WIP (salvaged, suite not run): D.md") in git_calls
    refspecs = [p[2] for p in pushes]
    assert "refs/heads/directive/r-d:refs/heads/directive/r-d" in refspecs
    assert "HEAD:refs/heads/wip/r-d" in refspecs
    assert [c["session"] for c in out["checkpointed"]] == ["recent"]
    assert out["checkpointed"][0]["sha"] == "abc123def456"


def test_push_failure_is_recorded_not_raised(tmp_path, monkeypatch):
    """No DNS right after boot: the push seam's failure lands in the audit
    entry, the commit stays local, and the mark still happened."""
    _devin_store(tmp_path, monkeypatch)
    log = _dispatch_log(tmp_path)
    _record(tmp_path)
    wt_root = tmp_path / "wt-root"
    (wt_root / "R--r-d").mkdir(parents=True)
    pushes = []

    def git(repo, *args):
        if args[:1] == ("status",):
            return 0, " M work.txt\n"
        if args[:1] == ("rev-parse",):
            return 0, "abc123def456\n"
        return 0, ""

    sm = _seams(tmp_path, log=log, wt_root=wt_root, git=git,
                push=lambda *a: pushes.append(a) or (False, "Could not resolve host"))
    out = boot_reconcile.run(_settings(tmp_path), "up", NOW, sm)

    assert out["marked"] == ["s1"]
    entry = out["checkpointed"][0]
    assert entry["pushed"] is False and entry["sha"] == "abc123def456"
    assert "Could not resolve host" in entry["note"]


def test_never_kills_anything(tmp_path, monkeypatch):
    """The fake pid table records every call: only liveness reads happened.
    And no name in the module's AST mentions ending a process."""
    _devin_store(tmp_path, monkeypatch)
    _record(tmp_path)
    pid_calls = []

    boot_reconcile.run(_settings(tmp_path), "up", NOW,
                       _seams(tmp_path, pid_calls=pid_calls))

    assert pid_calls and all(kind in ("pid_check", "proc_started")
                             for kind, _ in pid_calls)
    tree = ast.parse(Path(boot_reconcile.__file__).read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        for field in ("id", "name", "attr", "arg", "asname", "module"):
            value = getattr(node, field, None)
            if isinstance(value, str):
                names.add(value)
    bad = [n for n in names if "kill" in n.lower() or "terminate" in n.lower()]
    assert bad == []


def test_a_pid_check_that_raises_marks_nothing(tmp_path, monkeypatch):
    """'Cannot tell' is not dead: a liveness read that raises leaves the
    record `running` - never a guess."""
    _devin_store(tmp_path, monkeypatch)
    _record(tmp_path)

    def boom(pid):
        raise OSError("process table unreadable")

    sm = _seams(tmp_path)
    sm.pid_check = boom
    out = boot_reconcile.run(_settings(tmp_path), "up", NOW, sm)

    from devin_cli_mcp import runs as devin_runs
    assert out["marked"] == [] and devin_runs.load("s1").state == "running"


def test_audit_line_is_appended(tmp_path, monkeypatch):
    _devin_store(tmp_path, monkeypatch)
    _record(tmp_path)
    st = _settings(tmp_path)

    out = boot_reconcile.run(st, "up", NOW, _seams(tmp_path))

    lines = (st.state_dir / "boot-reconcile.jsonl").read_text(
        encoding="utf-8").splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row["v"] == 1 and row["ts"].startswith(NOW.date().isoformat())
    assert row["trigger"] == "up" and row["marked"] == out["marked"] == ["s1"]
    assert row["errors"] == out["errors"]
