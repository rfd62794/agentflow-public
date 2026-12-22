"""The per-agent resource sampler (Agent_Resource_Tracking_Directive).

Every OS read sits behind the `readers` seam, so these run on fakes - the one
exception is the last test, which samples this process's own tree to prove the
real readers work end to end.
"""

import itertools
import json
import os
import subprocess
import time
import pytest
from datetime import datetime, timedelta
from types import SimpleNamespace

from agentflow_loop import resource_sampler as rs
from agentflow_loop import resource_sampler_io


class Clock:
    """A monotonic clock stepping a fixed amount per call - cpu% deltas need
    controlled dt, and wall time never lies to the record."""
    def __init__(self, step=1.0):
        self.t = 0.0
        self.step = step

    def __call__(self):
        self.t += self.step
        return self.t


class FakeReaders:
    """tree_pids pops successive listings; the last one repeats (a live tree),
    so a list ending in [] is a tree that dies that tick."""

    def __init__(self, trees, rss=None, cpu=None):
        self._seq = [list(t) for t in trees] or [[]]
        self._rss = rss
        self._cpu = cpu
        self.calls = 0

    def tree_pids(self, root):
        self.calls += 1
        if len(self._seq) > 1:
            return self._seq.pop(0)
        return list(self._seq[0])

    def rss_mb(self, pid):
        if callable(self._rss):
            return self._rss(pid)
        return (self._rss or {}).get(pid, 0.0)

    def cpu_seconds(self, pid):
        if callable(self._cpu):
            return self._cpu(pid)
        return (self._cpu or {}).get(pid)


def _watch(tmp_path, readers, **kw):
    return rs.watch(state_dir=tmp_path, readers=readers,
                    sleeper=lambda s: False, clock=Clock(), **kw)


def _runs_lines(tmp_path):
    return (tmp_path / rs.RUNS_FILENAME).read_text(encoding="utf-8").splitlines()


def _live(tmp_path, pid, **over):
    doc = {"key": str(pid), "agent_kind": "devin", "repo": "R", "file": "d.md",
           "pid": pid, "rss_mb": 500.0, "cpu_pct": 40.0, "peak_mb": 700.0,
           "mean_mb": 500.0, "peak_cpu": 55.0, "mean_cpu": 40.0,
           "peak_worker_mb": 300.0, "samples": 4, "seconds": 61.0, "workers": 3,
           "started": "2026-10-08T11:00:00", "updated": "2026-10-08T11:01:00"}
    doc.update(over)
    path = tmp_path / rs.LIVE_DIRNAME / f"{pid}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


# --- watch(): the record, the aggregation, the one-line contract --------------

def test_watch_writes_one_record_with_every_field(tmp_path):
    cpu_seq = {9: [1.0, 2.0, 2.0], 10: [2.0, 4.0, 4.0]}
    readers = FakeReaders(
        trees=[[9, 10], [9, 10], []], rss={9: 100.0, 10: 200.0},
        cpu=lambda p: cpu_seq[p].pop(0) if len(cpu_seq[p]) > 1 else cpu_seq[p][0])
    rec = _watch(tmp_path, readers, pid=9, agent_kind="devin", repo="DemoRepo",
                 file="D.md", now=lambda: datetime(2026, 10, 8, 12, 0, 0))
    lines = _runs_lines(tmp_path)
    assert len(lines) == 1                          # ONE JSON line per run
    doc = json.loads(lines[0])
    for key in ("at", "agent_kind", "repo", "file", "pid", "peak_mb",
                "mean_mb", "peak_cpu", "mean_cpu", "seconds", "exit"):
        assert key in doc
    assert doc == rec
    assert doc["agent_kind"] == "devin" and doc["repo"] == "DemoRepo"
    assert doc["file"] == "D.md" and doc["pid"] == 9
    assert doc["peak_mb"] == 300.0 and doc["mean_mb"] == 300.0   # tree totals
    exp_cpu = round(100.0 * 3.0 / (1.0 * (os.cpu_count() or 1)), 1)
    assert doc["peak_cpu"] == exp_cpu and doc["mean_cpu"] == exp_cpu
    assert doc["exit"] == "exited"                  # tree died, no exit source
    assert doc["at"] == "2026-10-08T12:00:00"
    assert doc["peak_worker_mb"] == 200.0           # largest single child RSS
    assert doc["samples"] == 2


def test_the_live_file_is_removed_when_the_run_ends(tmp_path):
    readers = FakeReaders(trees=[[9], []], rss={9: 50.0}, cpu={9: 1.0})
    _watch(tmp_path, readers, pid=9, agent_kind="x")
    assert not (tmp_path / rs.LIVE_DIRNAME / "9.json").exists()


def test_a_never_seen_process_records_zeros_and_returns(tmp_path):
    readers = FakeReaders(trees=[[]])
    rec = _watch(tmp_path, readers, pid=999, agent_kind="x")
    assert rec["samples"] == 0 and rec["peak_mb"] == 0.0
    assert len(_runs_lines(tmp_path)) == 1


def test_a_raising_reader_never_fails_the_watch(tmp_path):
    readers = SimpleNamespace(tree_pids=lambda pid: 1 / 0,
                              rss_mb=lambda pid: 1 / 0,
                              cpu_seconds=lambda pid: 1 / 0)
    rec = _watch(tmp_path, readers, pid=9, agent_kind="x")
    assert rec["exit"] == "exited" and rec["samples"] == 0


def test_a_partially_raising_reader_is_swallowed_per_pid(tmp_path):
    def rss(pid):
        if pid == 10:
            raise OSError("pid gone mid-snapshot")
        return 100.0
    readers = FakeReaders(trees=[[9, 10], []], rss=rss, cpu={9: 1.0, 10: 2.0})
    rec = _watch(tmp_path, readers, pid=9, agent_kind="x")
    assert rec["peak_mb"] == 100.0                  # the live pid still counts


def test_an_unwritable_ledger_never_fails_the_watch(tmp_path):
    state_dir = tmp_path / "sd"
    state_dir.mkdir()
    (state_dir / rs.RUNS_FILENAME).mkdir()          # a dir where the file goes
    readers = FakeReaders(trees=[[9], []], rss={9: 50.0}, cpu={9: 1.0})
    rec = _watch(state_dir, readers, pid=9, agent_kind="x")
    assert rec["peak_mb"] == 50.0                   # record formed anyway


def test_stop_file_releases_the_watch_as_released(tmp_path):
    stop_file = tmp_path / "9.stop"
    readers = FakeReaders(trees=[[9], [9], [9]], rss={9: 10.0}, cpu={9: 1.0})
    ticks = {"n": 0}

    def sleeper(seconds):
        ticks["n"] += 1
        if ticks["n"] >= 1:
            stop_file.write_text("{}")             # release lands mid-watch
        return False

    rec = rs.watch(pid=9, agent_kind="claude-subagent", state_dir=tmp_path,
                   key="lease-a1", stop_file=stop_file, readers=readers,
                   sleeper=sleeper, clock=Clock(),
                   now=lambda: datetime(2026, 10, 8, 12))
    assert rec["exit"] == "released" and rec["samples"] >= 1


def test_max_seconds_ends_a_long_watch_as_max_age(tmp_path):
    readers = FakeReaders(trees=[[9]], rss={9: 10.0}, cpu={9: 1.0})
    rec = _watch(tmp_path, readers, pid=9, agent_kind="x", max_seconds=0.5)
    assert rec["exit"] == "max-age"


def test_exit_holder_stamps_the_runs_own_outcome(tmp_path):
    holder = {}
    readers = FakeReaders(trees=[[9], []], rss={9: 10.0}, cpu={9: 1.0})
    rec = _watch(tmp_path, readers, pid=9, agent_kind="verify-suite",
                 workers=4, exit_holder=holder | {"exit": 1})
    assert rec["exit"] == 1 and rec["workers"] == 4


def test_a_dispatch_watch_reads_the_exit_code_and_suspects_without_one(tmp_path):
    # No exit.json and no code by grace's end -> resource-kill-suspected.
    readers = FakeReaders(trees=[[9], []], rss={9: 50.0}, cpu={9: 1.0})
    log = tmp_path / "run.log"
    log.write_text("x", encoding="utf-8")
    rec = rs.watch(pid=9, agent_kind="devin", state_dir=tmp_path, repo="R",
                   file="d.md", log_path=log, readers=readers,
                   sleeper=lambda s: False, clock=Clock(), exit_poll_s=0,
                   now=lambda: datetime(2026, 10, 8, 12))
    assert rec["exit"] == "resource-kill-suspected"
    # A code in <log>.exit.json is the run's own end - never a kill.
    readers = FakeReaders(trees=[[10], []], rss={10: 50.0}, cpu={10: 1.0})
    (tmp_path / "run2.log.exit.json").write_text(
        json.dumps({"exit_code": 0}), encoding="utf-8")
    rec = rs.watch(pid=10, agent_kind="devin", state_dir=tmp_path, repo="R",
                   file="e.md", log_path=tmp_path / "run2.log", readers=readers,
                   sleeper=lambda s: False, clock=Clock())
    assert rec["exit"] == 0


# --- append / dedupe ------------------------------------------------------------

def test_append_never_writes_the_same_run_twice(tmp_path):
    path = tmp_path / rs.RUNS_FILENAME
    rec = rs.record(at=datetime(2026, 10, 8, 12), agent_kind="devin", repo="R",
                    file="d.md", pid=9, rss_series=[1], cpu_series=[1],
                    seconds=5, exit=0)
    assert rs.append(path, rec) and not rs.append(path, rec)
    assert rs.append(path, dict(rec, pid=10))
    assert len(path.read_text(encoding="utf-8").splitlines()) == 2


def test_read_records_skips_blank_and_broken_lines(tmp_path):
    path = tmp_path / "r.jsonl"
    path.write_text('{"a": 1}\n\nnot json\n[1, 2]\n{"b": 2}\n', encoding="utf-8")
    assert rs.read_records(path) == [{"a": 1}, {"b": 2}]
    assert rs.read_records(tmp_path / "missing.jsonl") == []


# --- the detached spawn --------------------------------------------------------

def test_spawn_builds_the_detached_watcher_argv(tmp_path):
    seen = {}
    ok = rs.spawn(4242, agent_kind="devin", state_dir=tmp_path, repo="R",
                  file="d.md", log_path="L.log", interval_s=5, key="k1",
                  popen=lambda argv, **kw: seen.update(argv=argv, kw=kw),
                  python="pythonX")
    assert ok
    argv = seen["argv"]
    assert argv[:2] == ["pythonX", "-m"]
    assert "agentflow_loop.resource_sampler" in argv
    for pair in (("--pid", "4242"), ("--kind", "devin"), ("--repo", "R"),
                 ("--file", "d.md"), ("--log", "L.log"), ("--interval", "5"),
                 ("--key", "k1"), ("--state-dir", str(tmp_path))):
        assert pair[0] in argv and pair[1] in argv
    if os.name == "nt":
        import subprocess
        assert seen["kw"]["creationflags"] & subprocess.CREATE_NO_WINDOW
    else:
        assert seen["kw"]["start_new_session"]


@pytest.mark.windows_only(reason="Windows creationflags")
def test_spawn_uses_create_no_window_without_detached_process(tmp_path):
    """uv's venv trampoline spawns the real python as a child; DETACHED_PROCESS leaves it no console, so that grandchild pops a visible one."""
    calls = []
    rs.spawn(4242, agent_kind="devin", state_dir=tmp_path,
             popen=lambda argv, **kw: calls.append((argv, kw)))
    flags = calls[0][1]["creationflags"]
    assert flags & subprocess.CREATE_NO_WINDOW
    assert not flags & subprocess.DETACHED_PROCESS


def test_a_failing_spawn_is_false_not_an_exception(tmp_path):
    def boom(argv, **kw):
        raise OSError("no process")
    assert rs.spawn(1, agent_kind="x", state_dir=tmp_path, popen=boom) is False


# --- tree_pids -------------------------------------------------------------------

def test_tree_pids_ends_when_a_reused_pid_closes_a_parent_cycle():
    """Windows keeps a dead parent's pid on its children. When a descendant of
    the sampled root reuses that pid, the parent map is a loop: the lane held
    12+ GB walking it (2026-12-09)."""
    lookups = itertools.count()

    class Pid(int):
        def __hash__(self):                  # one dict lookup per walked pid
            assert next(lookups) < 1000, "tree walk never ends"
            return int.__hash__(self)

    lane_parent, lane, suite, reused = Pid(10), Pid(20), Pid(30), Pid(5)
    # 5 spawned the lane's parent and exited; the suite's child now holds pid 5.
    pmap = {lane_parent: (reused, "pythonw"), lane: (lane_parent, "pythonw"),
            suite: (lane, "powershell"), reused: (suite, "git")}
    tree = resource_sampler_io._tree_pids(lambda: pmap)
    assert sorted(tree(30)) == [5, 10, 20, 30]


# --- session_root_pid ------------------------------------------------------------

def test_session_root_pid_climbs_to_the_top_claude_ancestor():
    pmap = {80: (90, "python"), 90: (100, "claude.exe"), 100: (1, "sshd"),
            1: (0, "init")}
    assert rs.session_root_pid(80, parent_map=lambda: pmap) == 90
    assert rs.session_root_pid(80, parent_map=lambda: {}) == 80
    assert rs.session_root_pid(80, parent_map=lambda: 1 / 0) == 80


def test_agent_kind_maps_install_scoped_names_to_families():
    assert rs.agent_kind("devin-tower") == "devin"
    assert rs.agent_kind("claude-laptop") == "claude"
    assert rs.agent_kind("aider") == "free"
    assert rs.agent_kind("antigravity-cleanroom") == "antigravity"
    assert rs.agent_kind("weird") == "weird"


# --- the in-process thread sampler ------------------------------------------------

def test_thread_sampler_writes_one_record_with_the_runs_exit(tmp_path):
    readers = FakeReaders(trees=[[9]], rss={9: 60.0}, cpu={9: 1.0})
    sampler = rs.Sampler(agent_kind=rs.VERIFY_KIND, state_dir=tmp_path,
                         workers=3, interval_s=0.01, readers=readers)
    sampler.start(SimpleNamespace(pid=9))
    live = tmp_path / rs.LIVE_DIRNAME / "9.json"
    for _ in range(200):                            # let the thread see the tree
        if live.exists():
            break
        time.sleep(0.01)
    rec = sampler.finish(0)
    assert rec["exit"] == 0 and rec["workers"] == 3
    assert rec["agent_kind"] == "verify-suite" and rec["samples"] >= 1
    assert len(_runs_lines(tmp_path)) == 1


# --- typical cost (item 3) --------------------------------------------------------

def _seed(path, kind, values, field="peak_mb", pid0=100, cpu=False):
    for i, v in enumerate(values):
        rec = {"at": f"2026-10-{(i % 28) + 1:02d}T00:00:00", "agent_kind": kind,
               "repo": "R", "file": "d.md", "pid": pid0 + i, field: v,
               "exit": 0}
        if cpu:
            rec["peak_cpu"] = v / 10
        rs.append(path, rec)


def test_typical_cost_p90s_the_last_n_runs(tmp_path):
    path = tmp_path / rs.RUNS_FILENAME
    _seed(path, "devin", [100, 200, 300, 400, 500, 600], cpu=True)
    cost = rs.typical_cost(rs.read_records(path), "devin", n_runs=5)
    # last 5 of 6 = [200..600]: p90 index ceil(4.5)-1 = 4 -> 600
    assert cost == {"peak_mb": 600.0, "peak_cpu": 60.0, "n": 5}
    assert rs.typical_cost(rs.read_records(path), "claude") is None


def test_typical_worker_mb_uses_verify_suite_records_only(tmp_path):
    path = tmp_path / rs.RUNS_FILENAME
    for i, mb in enumerate([800, 900, 1000, 1100, 1200]):
        rs.append(path, {"at": f"2026-10-{i + 1:02d}T00:00:00",
                         "agent_kind": "verify-suite", "repo": "", "file": "",
                         "pid": 200 + i, "peak_mb": 3 * mb,
                         "peak_worker_mb": mb, "exit": 0})
    rs.append(path, {"at": "2026-10-09T00:00:00", "agent_kind": "verify-suite",
                     "repo": "", "file": "", "pid": 299, "peak_mb": 1,
                     "exit": 0})                    # no peak_worker_mb: skipped
    rs.append(path, {"at": "2026-10-09T01:00:00", "agent_kind": "devin",
                     "repo": "R", "file": "d.md", "pid": 300, "peak_mb": 1,
                     "peak_worker_mb": 9999, "exit": 0})  # wrong kind: skipped
    assert rs.typical_worker_mb(rs.read_records(path)) == {"p90": 1200.0, "n": 5}


def _limits(**kw):
    base = dict(agent_ram_gb=1.5, agent_cpu_pct=25, typical_cost_runs=20,
                typical_cost_min_samples=5)
    base.update(kw)
    return SimpleNamespace(**base)


def test_priced_uses_the_kinds_p90_once_the_floor_is_met(tmp_path):
    path = tmp_path / rs.RUNS_FILENAME
    for i, mb in enumerate([2000.0] * 4 + [3000.0]):
        rs.append(path, {"at": f"2026-10-{i + 1:02d}T00:00:00", "agent_kind": "devin",
                         "repo": "R", "file": "d.md", "pid": 100 + i, "peak_mb": mb,
                         "peak_cpu": 30.0, "exit": 0})
    out = rs.priced(_limits(), tmp_path, "devin")
    # p90 of [2000,2000,2000,2000,3000] = 3000 MB -> 2.93 GB; cpu p90 = 30.0
    assert out["measured"] and out["n"] == 5
    assert out["ram_gb"] == 3000.0 / 1024
    assert out["cpu_pct"] == 30.0


def test_priced_clamps_into_the_flat_guess_bracket(tmp_path):
    path = tmp_path / rs.RUNS_FILENAME
    # peak_mb 6144 = 6 GB > 4 x 1.5 GB -> ceiling; a 100 MB run would be
    # under the 0.5 x floor -> 0.75 GB. cpu_pct 200 > 4 x 25 -> 100.
    _seed(path, "devin", [6144.0] * 5, cpu=True)
    out = rs.priced(_limits(), tmp_path, "devin")
    assert out["measured"] and out["ram_gb"] == 1.5 * 4
    assert out["cpu_pct"] == 25 * 4
    _seed(path, "claude", [100.0] * 5, pid0=500)
    out = rs.priced(_limits(), tmp_path, "claude")
    assert out["measured"] and out["ram_gb"] == 1.5 * 0.5


def test_priced_is_the_flat_guess_below_the_sample_floor(tmp_path):
    path = tmp_path / rs.RUNS_FILENAME
    _seed(path, "devin", [9000.0] * 4)                    # one short of the floor
    out = rs.priced(_limits(), tmp_path, "devin")
    assert out == {"ram_gb": 1.5, "cpu_pct": 25, "n": 4, "measured": False}


def test_priced_is_flat_on_a_missing_or_unreadable_ledger(tmp_path):
    out = rs.priced(_limits(), tmp_path / "never-written", "devin")
    assert out == {"ram_gb": 1.5, "cpu_pct": 25, "n": 0, "measured": False}
    out = rs.priced(_limits(), None, "devin")             # state_dir never resolved
    assert out["measured"] is False and out["ram_gb"] == 1.5


def test_priced_honours_the_configured_window_and_floor(tmp_path):
    path = tmp_path / rs.RUNS_FILENAME
    _seed(path, "devin", [500.0] * 2)                     # under the default floor
    out = rs.priced(_limits(typical_cost_min_samples=2), tmp_path, "devin")
    assert out["measured"] and out["n"] == 2
    # floor met: the floor still clamps - 500 MB is under 0.5 x 1.5 GB
    assert out["ram_gb"] == 0.75


def test_stop_lease_writes_the_watchers_stop_file(tmp_path):
    assert rs.stop_lease(tmp_path, "a-sonnet-1")
    assert (tmp_path / rs.WATCH_DIRNAME / "a-sonnet-1.stop").is_file()
    assert rs.stop_lease(tmp_path / "gone" / "deep", "x")


# --- the resources block (item 4) --------------------------------------------------

def test_publish_block_carries_live_agents_and_per_kind_costs(tmp_path):
    _live(tmp_path, 9)
    path = tmp_path / rs.RUNS_FILENAME
    _seed(path, "devin", [1000.0] * 6)
    _seed(path, "claude", [500.0, 600.0], pid0=200)
    block = rs.publish_block(tmp_path)
    assert block["agents"]["9"]["rss_mb"] == 500.0
    assert block["typical"]["devin"]["source"] == "measured"
    assert block["typical"]["devin"]["n"] == 6
    assert block["typical"]["devin"]["peak_mb"] == 1000.0
    # two records < min_samples: data published, source says flat guess
    assert block["typical"]["claude"]["source"] == "flat guess"
    assert block["typical"]["claude"]["n"] == 2


def test_publish_block_tolerates_an_empty_state_dir(tmp_path):
    assert rs.publish_block(tmp_path) == {"agents": {}, "typical": {}}


# --- resource-kill suspicion (item 5) ----------------------------------------------

def test_suspected_writes_the_line_with_the_last_sample(tmp_path):
    _live(tmp_path, 9)
    out = rs.suspected(tmp_path, repo="R", file="d.md", pid=9,
                       log=str(tmp_path / "run.log"), poll_s=0,
                       now=datetime(2026, 10, 8, 12))
    assert out["exit"] == "resource-kill-suspected"
    assert out["peak_mb"] == 700.0 and out["samples"] == 4
    assert out["workers"] == 3 and out["peak_worker_mb"] == 300.0
    assert len(_runs_lines(tmp_path)) == 1
    assert not (tmp_path / rs.LIVE_DIRNAME / "9.json").exists()
    # idempotent: a second detection returns the record, writes nothing new
    again = rs.suspected(tmp_path, repo="R", file="d.md", pid=9,
                         log=str(tmp_path / "run.log"), poll_s=0)
    assert again["exit"] == "resource-kill-suspected"
    assert len(_runs_lines(tmp_path)) == 1


def test_suspected_ignores_a_measured_exit(tmp_path):
    log = tmp_path / "run.log"
    log.write_text("x", encoding="utf-8")
    (tmp_path / "run.log.exit.json").write_text(
        json.dumps({"exit_code": 3}), encoding="utf-8")
    _live(tmp_path, 9)
    assert rs.suspected(tmp_path, repo="R", file="d.md", pid=9, log=str(log),
                        poll_s=0) is None
    assert not (tmp_path / rs.RUNS_FILENAME).exists()


def test_suspected_none_when_never_sampled(tmp_path):
    assert rs.suspected(tmp_path, repo="R", file="d.md", pid=9,
                        log=str(tmp_path / "l"), poll_s=0) is None


def test_suspected_respects_the_watchers_own_record(tmp_path):
    rs.append(tmp_path / rs.RUNS_FILENAME,
              rs.record(at=datetime(2026, 10, 8, 12), agent_kind="devin",
                        repo="R", file="d.md", pid=9, rss_series=[1],
                        cpu_series=[1], seconds=5, exit=2))
    assert rs.suspected(tmp_path, repo="R", file="d.md", pid=9,
                        log=str(tmp_path / "l"), poll_s=0) is None


def test_suspected_24h_counts_recent_suspects_and_names_kinds(tmp_path):
    path = tmp_path / rs.RUNS_FILENAME
    pids = itertools.count(900)
    now = datetime(2026, 10, 8, 12)

    def line(exit, at, kind="devin"):
        rs.append(path, {"at": at.isoformat(), "agent_kind": kind, "repo": "R",
                         "file": "d.md", "pid": next(pids), "peak_mb": 1,
                         "exit": exit})

    line("resource-kill-suspected", now - timedelta(hours=1))
    line("resource-kill-suspected", now - timedelta(hours=2), kind="claude")
    line("resource-kill-suspected", now - timedelta(hours=30))   # stale
    line(0, now - timedelta(hours=1))                          # clean exit
    n, kinds = rs.suspected_24h(tmp_path, now)
    assert n == 2 and kinds == ("claude", "devin")


# --- the module entry point and the real readers ------------------------------------

def test_main_entry_writes_a_record_for_a_dead_pid(tmp_path):
    assert rs.main(["--pid", "999999999", "--kind", "test",
                    "--state-dir", str(tmp_path)]) == 0
    lines = _runs_lines(tmp_path)
    assert len(lines) == 1
    assert json.loads(lines[0])["agent_kind"] == "test"


def test_main_entry_resolves_state_dir_from_the_install(tmp_path, monkeypatch):
    """The devin_cli_mcp detached spawn passes no --state-dir (it holds no
    settings): main resolves the install's state dir itself and still lands
    the record in <state_dir>/resource-runs.jsonl."""
    monkeypatch.setattr(rs, "install_sampling", lambda: (tmp_path, 15.0))
    assert rs.main(["--pid", "999999999", "--kind", "devin"]) == 0
    lines = _runs_lines(tmp_path)
    assert len(lines) == 1
    assert json.loads(lines[0])["agent_kind"] == "devin"


def test_main_entry_without_state_dir_or_install_is_a_noop(monkeypatch):
    """No --state-dir and no resolvable install config: the watcher exits 0
    having written nothing - evidence, never a gate."""
    monkeypatch.setattr(rs, "install_sampling", lambda: None)
    assert rs.main(["--pid", "999999999", "--kind", "devin"]) == 0


def test_real_readers_sample_the_test_process(tmp_path):
    """A live sample on this test's own tree: stdlib/ctypes readers on real OS
    data - and one honest record line (a report-sample row looks like this)."""
    readers = rs.default_readers()
    assert os.getpid() in readers.tree_pids(os.getpid())
    rec = rs.watch(pid=os.getpid(), agent_kind="test", state_dir=tmp_path,
                   readers=readers, sleeper=lambda s: False,
                   max_seconds=0.01)
    assert rec["peak_mb"] > 0 and rec["samples"] >= 1
    assert rec["exit"] == "max-age"
