import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace as NS


from agentflow_loop import detect

NOW = datetime(2026, 9, 19, 10, 0)


def d(repo="R", name="f.md", block=True, status="Review", branch="directive/r-f", mtime=None):
    return NS(repo=repo, path=Path(f"C:/x/{repo}/docs/directives/{name}"), has_queue_block=block,
              explicit_status=status, branch=branch, base_branch=None,
              last_modified=(mtime or NOW).timestamp())


def test_review_new_sha_only(tmp_path):
    items = [d(), d(name="g.md", status="Queued")]
    out = detect.review(items, set(), tmp_path, NOW, True, head=lambda root, br: "abc123")
    assert [t["kind"] for t in out] == ["review"] and out[0]["key"] == "review:R/f.md@abc123"
    assert out[0]["workdir"] == str(tmp_path / "R")
    assert detect.review(items, {"review:R/f.md@abc123"}, tmp_path, NOW, True, head=lambda r, b: "abc123") == []
    assert detect.review(items, set(), tmp_path, NOW, True, head=lambda r, b: None) == []


def test_review_prefers_existing_worktree(tmp_path):
    wt = tmp_path / ".worktrees" / "R--r-f"
    wt.mkdir(parents=True)
    out = detect.review([d()], set(), tmp_path, NOW, True, head=lambda r, b: "s")
    assert out[0]["workdir"] == str(wt)


def test_exited_only_dead_pids():
    items = [d(status="In progress")]
    runs = {("r", "f.md"): {"pid": 42, "proc_started": 1.0, "log": "L"}}
    assert detect.exited(items, runs, lambda pid, proc_started=None: True, set(), NOW, True) == []
    out = detect.exited(items, runs, lambda pid, proc_started=None: False, set(), NOW, True)
    assert out[0]["key"] == "exited:R/f.md@42" and out[0]["log"] == "L"
    assert detect.exited(items, runs, lambda pid, proc_started=None: False, {"exited:R/f.md@42"}, NOW, True) == []


def test_exited_a_record_without_a_pid_counts_as_dead_not_a_crash():
    # A malformed runs.jsonl line used to raise KeyError and kill the detection pass.
    items = [d(status="In progress")]
    for run in ({"log": "L"}, {"pid": None}, {"pid": "not-a-pid"}):
        runs = {("r", "f.md"): run}
        out = detect.exited(items, runs, lambda pid, proc_started=None: True, set(), NOW, True)
        assert out[0]["key"] == f"exited:R/f.md@{run.get('pid')}"
    runs = {("r", "f.md"): {"pid": 42, "proc_started": 1.0}}
    assert detect.exited(items, runs, lambda pid, proc_started=None: True, set(), NOW, True) == []
    assert detect.exited(items, runs, lambda pid, proc_started=None: False, set(), NOW, True)[0]["pid"] == 42


def test_exited_files_a_resource_kill_record_from_the_last_sample(tmp_path):
    """Item 5: a dead dispatch with no exit code copies its last live sample to
    resource-runs.jsonl as resource-kill-suspected - evidence the doctor check
    counts, never a gate on the exited trigger itself."""
    sd = tmp_path / "sd"
    live = sd / "resource-live" / "42.json"
    live.parent.mkdir(parents=True)
    live.write_text(json.dumps({"pid": 42, "agent_kind": "devin",
                                "peak_mb": 700.0, "mean_mb": 500.0,
                                "peak_cpu": 55.0, "mean_cpu": 40.0,
                                "samples": 4, "seconds": 61.0}), encoding="utf-8")
    items = [d(status="In progress")]
    runs = {("r", "f.md"): {"pid": 42, "log": str(tmp_path / "run.log")}}
    out = detect.exited(items, runs, lambda pid, proc_started=None: False,
                        set(), NOW, True, state_dir=sd)
    assert out[0]["key"] == "exited:R/f.md@42"          # the trigger still lands
    rec = json.loads((sd / "resource-runs.jsonl")
                     .read_text(encoding="utf-8").splitlines()[0])
    assert rec["exit"] == "resource-kill-suspected" and rec["pid"] == 42
    assert rec["peak_mb"] == 700.0


def test_exited_never_suspects_a_measured_exit_or_a_missing_state_dir(tmp_path):
    sd = tmp_path / "sd"
    live = sd / "resource-live" / "42.json"
    live.parent.mkdir(parents=True)
    live.write_text(json.dumps({"pid": 42, "agent_kind": "devin", "peak_mb": 700.0}),
                    encoding="utf-8")
    log = tmp_path / "run.log"
    (tmp_path / "run.log.exit.json").write_text(json.dumps({"exit_code": 0}),
                                                encoding="utf-8")
    items = [d(status="In progress")]
    runs = {("r", "f.md"): {"pid": 42, "log": str(log)}}
    out = detect.exited(items, runs, lambda pid, proc_started=None: False,
                        set(), NOW, True, state_dir=sd)
    assert out[0]["key"] == "exited:R/f.md@42"
    assert not (sd / "resource-runs.jsonl").exists()   # exit code 0 is no kill
    # state_dir=None (a standalone tick) leaves the suspicion path alone
    runs = {("r", "f.md"): {"pid": 43, "log": str(tmp_path / "other.log")}}
    out = detect.exited(items, runs, lambda pid, proc_started=None: False,
                        set(), NOW, True)
    assert out[0]["key"] == "exited:R/f.md@43"


def test_exited_never_fires_on_an_interactively_claimed_row():
    """Interactive_Claim_Edge: the newest -> In progress entry carries the
    claim marker, so a dead pid left from an older dispatch is not this row's
    to judge - the claim created no run record."""
    item = d(status="In progress")
    item.queue_log = (
        "2026-09-19 09:00 · robert-claude-tower · Queued → In progress — "
        "interactive claim: on it; no dispatch",)
    runs = {("r", "f.md"): {"pid": 42, "log": "L"}}
    out = detect.exited([item], runs, lambda pid, proc_started=None: False, set(), NOW, True)
    assert out == []


def test_triage_recent_unqueued_only():
    fresh = d(block=False, status=None, mtime=NOW - timedelta(days=1))
    old = d(name="old.md", block=False, status=None, mtime=NOW - timedelta(days=30))
    legacy = d(name="leg.md", block=False, status="Ready for implementation")
    out = detect.triage([fresh, old, legacy], set(), NOW, True, 7)
    assert [t["file"] for t in out] == ["f.md"]


def test_memory_once_per_day_after_seven():
    assert detect.memory(set(), datetime(2026, 9, 19, 6, 30), False) == []
    out = detect.memory(set(), NOW, True)
    assert out[0]["key"] == "memory:2026-09-19"
    assert detect.memory({"memory:2026-09-19"}, NOW, True) == []


def test_branch_head_missing_branch(tmp_path):
    assert detect.branch_head(tmp_path, "nope") is None


def test_branch_head_reads_the_remote_tip_over_a_stale_local_ref(tmp_path):
    """2026-09-26: an old worktree left the LOCAL directive/* ref at the base commit
    while the remote held 7 work commits; the review trigger took the stale local
    sha and the pre-check blocked "no commits beyond main"."""
    import subprocess

    def git(cwd, *args):
        return subprocess.run(["git", "-C", str(cwd), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    remote, repo = tmp_path / "remote.git", tmp_path / "repo"
    git(tmp_path, "init", "-q", "--bare", str(remote))
    git(tmp_path, "init", "-q", "-b", "main", str(repo))
    for k, v in (("user.email", "t@t"), ("user.name", "t"), ("commit.gpgsign", "false")):
        git(repo, "config", k, v)
    git(repo, "remote", "add", "origin", str(remote))
    git(repo, "commit", "-q", "--allow-empty", "-m", "base")
    git(repo, "branch", "directive/d")                      # the stale local ref, at base
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "-q", "-c", "work")
    git(repo, "commit", "-q", "--allow-empty", "-m", "real work")
    tip = git(repo, "rev-parse", "HEAD")
    git(repo, "push", "-q", "origin", "work:directive/d", "main:main")
    git(repo, "fetch", "-q", "origin")
    assert git(repo, "rev-parse", "refs/heads/directive/d") == base
    assert detect.branch_head(repo, "directive/d") == tip[:12]
