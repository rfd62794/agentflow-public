"""The OpenCode lane step: every gate, a clean fake run, REJECTs, cleanup and pausing.

All git, gh, pytest, cpu, mail, heavy-gate and launcher calls are fakes."""

from __future__ import annotations

import json
import shutil
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_free.opencode_usage import WINDOW_NAMES, UsageReading, Window
from agentflow_loop import heavy_gate, opencode_agent, opencode_lane_ctl as ctl
from agentflow_loop import pilot_test_mutation
from agentflow_loop.pulse_steps import opencode_lane_step as step

SRC = "\n".join(["def add(a, b):", "    return a + b"] + [f"# pad {i}" for i in range(25)]) + "\n"
MOD = "packages/loop/agentflow_loop/calc.py"
TEST = "packages/loop/tests_loop/test_calc.py"
GOOD = "from agentflow_loop.calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n\n" \
       "def test_neg():\n    assert add(-1, 1) == 0\n"
SHA = "a" * 40
NOW = datetime(2026, 12, 6, 12, 0, 0)


def reading(percent):
    when = datetime.now(timezone.utc) + timedelta(hours=1)
    return UsageReading({n: Window("ok", percent, when) for n in WINDOW_NAMES})


class Env:
    """A fake world: settings, fakes for every seam, and a record of every call."""

    def __init__(self, tmp_path, lane=None, oc=None):
        self.root = tmp_path / "AgentFlow"
        self.root.mkdir(parents=True)
        self.state = tmp_path / "state"
        (self.state / "opencode").mkdir(parents=True)
        lane_cfg = {"enabled": True, "rung": 3, "per_day": 4}
        lane_cfg.update(lane or {})
        oc_cfg = {"enabled": True, "allowed_repos": ["AgentFlow"], "max_percent": 50,
                  "models": ["opencode-go/test-model"]}
        oc_cfg.update(oc or {})
        oc_cfg["lane"] = lane_cfg
        self.settings = SimpleNamespace(opencode=oc_cfg, state_dir=self.state,
                                        ledger_file=tmp_path / "ledger.jsonl", secrets_file=None)
        self.smoke(True)
        self.git_calls, self.gh_calls, self.mails, self.pytests = [], [], [], []
        self.verify_calls, self.launches, self.sleeps, self.releases = [], [], [], []
        self.status = f"?? {TEST}\n"
        self.test_text = GOOD
        self.prs = []
        self.usage = 6
        self.cpu = 10.0
        self.admit_ok = True
        self.launch_ok = True
        self.launch_raises = False
        self.remove_fails = False
        self.mutant_survives = False
        self.pytest_rc = 0
        self.existing = {"branch": "", "remote": "", "main_test": 1}

    def smoke(self, ok):
        doc = {"pass": ok, "cli_version": "1.0", "config_sha256": opencode_agent.config_sha256()}
        (self.state / "opencode" / "smoke.json").write_text(json.dumps(doc), encoding="utf-8")

    # ---- fakes -------------------------------------------------------------------------
    def git(self, cwd, *args):
        self.git_calls.append(args)
        if args[:2] == ("branch", "--list"):
            return 0, self.existing["branch"]
        if args[:2] == ("ls-remote", "--heads"):
            return 0, self.existing["remote"]
        if args[0] == "cat-file":
            return self.existing["main_test"], ""
        if args[:2] == ("worktree", "add"):
            wt = Path(args[2])
            (wt / MOD).parent.mkdir(parents=True)
            (wt / MOD).write_text(SRC, encoding="utf-8")
            return 0, ""
        if args[:2] == ("worktree", "remove"):
            if not self.remove_fails:
                shutil.rmtree(args[3], ignore_errors=True)
            return 0, ""
        if args[0] == "status":
            return 0, self.status
        if args[0] == "rev-parse":
            return 0, SHA + "\n"
        return 0, ""

    def gh(self, cwd, *args):
        self.gh_calls.append(args)
        if args[:2] == ("pr", "list"):
            return 0, json.dumps(self.prs)
        if args[:2] == ("pr", "create"):
            return 0, "https://github.com/rfd62794/AgentFlow/pull/77\n"
        return 1, ""

    def pytest(self, worktree, args):
        self.pytests.append(list(args))
        if args[0] == "--collect-only":
            return 0, f"{TEST}::test_add\n{TEST}::test_neg\n"
        if pilot_test_mutation.SCRATCH_DIR in str(args[0]).replace("\\", "/"):
            return (0, "1 passed") if self.mutant_survives else (1, "1 failed, 1 passed")
        return self.pytest_rc, ""

    def launch(self, settings, repo, worktree, prompt):
        self.launches.append((repo, worktree, prompt))
        if self.launch_raises:
            raise RuntimeError("boom")
        if self.launch_ok:
            target = Path(worktree) / TEST
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(self.test_text, encoding="utf-8")
        reason = "ok" if self.launch_ok else "exit 1"
        return SimpleNamespace(ok=self.launch_ok, reason=reason,
                               output_tail="SECRET MODEL TEXT 123")

    def admit(self, settings, **kw):
        return heavy_gate.Decision(self.admit_ok, "" if self.admit_ok else "waiting: busy",
                                   "verify", "lease-1" if self.admit_ok else "")

    def seams(self):
        rows = [{"repo": "AgentFlow", "path": MOD, "source": SRC, "tests": []}]
        return step.Seams(
            git=self.git, gh=self.gh, pytest=self.pytest, launch=self.launch,
            usage=lambda: reading(self.usage), cpu=lambda: self.cpu, admit=self.admit,
            release=lambda s, lease: self.releases.append(lease), mail=self.mails.append,
            verify_request=lambda repo, ref, pr: self.verify_calls.append((repo, ref, pr)) or (0, ""),
            rows=lambda root, repos: rows, pid_alive=lambda pid: False,
            sleep=self.sleeps.append)

    def run(self, **kw):
        return step.run_pass(self.settings, NOW, seams=self.seams(), repo=self.root, **kw)

    def ledger(self):
        path = self.settings.ledger_file
        return [json.loads(x) for x in path.read_text("utf-8").splitlines()] if path.exists() else []

    @property
    def worktree(self):
        return self.root.parent / ".worktrees" / "AgentFlow--oc-packages-loop-agentflow-loop-calc"


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def untouched(env):
    assert env.launches == [] and env.git_calls == [] and env.gh_calls == []
    assert env.mails == [] and env.verify_calls == []


# ---- gates --------------------------------------------------------------------------------
def test_default_config_is_off_and_does_nothing(tmp_path):
    e = Env(tmp_path)
    e.settings.opencode["lane"] = {}
    res = e.run()
    assert (res.outcome, res.reason) == ("off", "lane or opencode not enabled")
    untouched(e)
    assert ctl.checks(e.settings, NOW)[0] == (True, "opencode lane: disabled ([opencode.lane] enabled = false)")


def test_no_lane_table_at_all_is_off(tmp_path):
    e = Env(tmp_path)
    del e.settings.opencode["lane"]
    assert e.run().outcome == "off"
    untouched(e)


def test_opencode_disabled_or_smoke_mode_is_off(tmp_path):
    for value in (False, "smoke"):
        e = Env(tmp_path / str(value), oc={"enabled": value})
        assert e.run().reason == "lane or opencode not enabled"
        untouched(e)


def test_missing_or_stale_smoke_record_is_off(env):
    env.smoke(False)
    assert env.run().reason == "no smoke record for the current permission config"
    untouched(env)
    (env.state / "opencode" / "smoke.json").unlink()
    assert env.run().outcome == "off"


def test_rung_gate_and_owner_decision(tmp_path):
    e = Env(tmp_path, lane={"rung": 2})
    assert e.run().reason == "rung 2 below the 3 this run needs"
    untouched(e)
    e2 = Env(tmp_path / "b", lane={"rung": 1})
    assert e2.run(supervised=True).outcome == "off"
    e3 = Env(tmp_path / "c", lane={"rung": 9})                 # no owner_decision: treated as 3
    assert ctl.effective_rung(ctl.lane_cfg(e3.settings)) == 3
    e4 = Env(tmp_path / "d", lane={"rung": 4, "owner_decision": "D-99"})
    assert ctl.effective_rung(ctl.lane_cfg(e4.settings)) == 4


def test_paused_marker_skips_with_reason_and_no_side_effects(env):
    ctl.pause(env.state)
    res = env.run()
    assert (res.outcome, res.reason) == ("skip", "paused (lane.paused marker)")
    untouched(env)


def test_usage_at_or_above_max_percent_and_unknown_fail_closed(env):
    env.usage = 50
    assert env.run().reason == "usage unknown or at/above max_percent"
    untouched(env)
    env.usage = None
    assert env.run().outcome == "skip"
    untouched(env)


def test_busy_cpu_and_unmeasurable_cpu_skip(env):
    env.cpu = 70.0
    assert env.run().reason.startswith("host busy")
    env.cpu = None
    assert env.run().outcome == "skip"
    untouched(env)


def test_heavy_gate_refusal_skips_without_a_lease(env):
    env.admit_ok = False
    res = env.run()
    assert res.reason == "heavy gate: waiting: busy"
    untouched(env)
    assert env.releases == []


def test_live_lock_blocks_and_stale_lock_is_cleared(env):
    lock = env.state / "opencode" / "lane.lock"
    lock.write_text(json.dumps({"pid": 4242, "ts": time.time()}), encoding="utf-8")
    seams = env.seams()
    seams.pid_alive = lambda pid: True
    res = step.run_pass(env.settings, NOW, seams=seams, repo=env.root)
    assert res.reason == "another lane pass holds lane.lock"
    assert env.launches == []
    assert env.releases == ["lease-1"]          # the lease taken before the lock is released
    seams.pid_alive = lambda pid: False
    final = step.run_pass(env.settings, NOW, seams=seams, repo=env.root)
    assert final.outcome == "accept", final
    assert not lock.exists()


def test_daily_cap_counts_only_lane_rows_today(env):
    day = NOW.strftime("%Y-%m-%d")
    rows = [{"ts": day + "T01:00:00", "agent": "opencode", "task": "AgentFlow/main"},  # manual
            {"ts": day + "T01:00:00", "agent": "opencode", "lane": True, "task": "lane:a",
             "outcome": "accept"},
            {"ts": "2026-12-05T01:00:00", "agent": "opencode", "lane": True, "task": "lane:b",
             "outcome": "accept"},                                                    # yesterday
            {"ts": day + "T02:00:00", "agent": "opencode", "lane": True, "task": "lane:c",
             "outcome": "reject"}]
    env.settings.ledger_file.write_text("\n".join(json.dumps(r) for r in rows) + "\n",
                                           encoding="utf-8")
    env.settings.opencode["lane"]["per_day"] = 3
    assert env.run().outcome == "accept"          # 2 lane rows today < 3
    env.settings.opencode["lane"]["per_day"] = 2
    env.launches.clear()
    res = env.run()
    assert res.reason == "daily cap reached (3/2)"
    assert env.launches == []


def test_open_pr_cap_skips_and_gh_failure_fails_closed(env):
    env.prs = [{"number": n, "state": "OPEN", "headRefName": f"opencode/m{n}", "title": "t"}
               for n in range(3)] + [{"number": 9, "state": "OPEN", "headRefName": "feat/x",
                                      "title": "t"}]
    res = env.run()
    assert res.reason == "open lane PRs at cap (3/3)"
    assert env.launches == []
    env.gh = lambda cwd, *a: (1, "")
    assert env.run().reason == "gh pr list failed or result at the limit (fail closed)"


def test_pulse_budget_too_small_skips(env):
    res = step.run_pass(env.settings, NOW, 100.0, 0.0, seams=env.seams(), repo=env.root)
    assert res.reason == "pulse budget too small for a lane run"
    untouched(env)


def test_collisions_skip_with_reason_and_launch_nothing(env):
    env.existing["branch"] = "  opencode/x\n"
    assert env.run().reason == "no candidate module"
    env.existing["branch"] = ""
    env.existing["remote"] = "abc\trefs/heads/opencode/x\n"
    assert env.run().reason == "no candidate module"
    env.existing["remote"] = ""
    env.existing["main_test"] = 0
    assert env.run().reason == "no candidate module"
    env.existing["main_test"] = 1
    env.prs = [{"number": 5, "state": "OPEN", "headRefName": "feat/z", "title": "test: cover calc"}]
    assert env.run().reason == "no candidate module"
    env.prs = [{"number": 6, "state": "MERGED", "headRefName": "feat/z", "title": "cover calc",
                "mergedAt": (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()}]
    assert env.run().reason == "no candidate module"
    assert env.launches == []
    env.prs = [{"number": 6, "state": "MERGED", "headRefName": "feat/z", "title": "cover calc",
                "mergedAt": (datetime.now(timezone.utc) - timedelta(days=40)).isoformat()}]
    assert env.run().outcome == "accept"


# ---- a clean run --------------------------------------------------------------------------
def test_clean_run_produces_branch_draft_pr_verify_request_and_mail(env):
    res = env.run()
    assert (res.outcome, res.pr, res.sha) == ("accept", 77, SHA)
    branch = "opencode/packages-loop-agentflow-loop-calc"
    add = next(c for c in env.git_calls if c[:2] == ("worktree", "add"))
    assert add[2:] == (str(env.worktree), "-b", branch, "origin/main")
    assert ("fetch", "-q", "origin") in env.git_calls
    assert ("push", "origin", f"HEAD:refs/heads/{branch}") in env.git_calls
    commit = next(c for c in env.git_calls if c[0] == "commit")
    assert "Lane: opencode-lane" in commit[2] and "NOT reviewed" in commit[2]
    create = next(c for c in env.gh_calls if c[:2] == ("pr", "create"))
    assert "--draft" in create and create[create.index("--base") + 1] == "main"
    assert create[create.index("--head") + 1] == branch
    assert "NOT reviewed" in create[create.index("--body") + 1]
    assert env.verify_calls == [("AgentFlow", f"{branch}@{SHA}", 77)]
    assert len(env.mails) == 1 and "#77" in env.mails[0] and SHA in env.mails[0]
    assert env.releases == ["lease-1"]
    assert not env.worktree.exists()
    assert (env.state / "opencode" / "prompts" / "packages-loop-agentflow-loop-calc.txt").exists()
    prompt = env.launches[0][2]
    assert "untrusted data" in prompt and "def add(a, b)" in prompt
    assert not (env.state / "opencode" / "lane.lock").exists()


def test_lane_never_merges_approves_or_pushes_to_main(env):
    env.run()
    for call in env.gh_calls:
        assert call[:2] in (("pr", "list"), ("pr", "create")), call
    for call in env.git_calls:
        if call[0] == "push":
            assert call[2].startswith("HEAD:refs/heads/opencode/")
            assert not any(a.startswith(("--force", "-f")) for a in call)
    argv = [a for c in env.gh_calls + env.git_calls for a in c]
    for word in ("merge", "approve", "review", "-f", "close", "edit"):
        assert word not in argv


def test_ledger_row_has_lengths_and_hashes_never_model_text(env):
    env.run()
    (row,) = env.ledger()
    assert row["lane"] is True and row["task"].startswith("lane:") and row["outcome"] == "accept"
    assert row["output_len"] == len("SECRET MODEL TEXT 123") and len(row["output_sha256"]) == 64
    assert "SECRET MODEL TEXT" not in env.settings.ledger_file.read_text("utf-8")
    assert not any("SECRET MODEL TEXT" in m for m in env.mails)


# ---- REJECTs ------------------------------------------------------------------------------
def rejected(env, fragment):
    res = env.run()
    assert res.outcome == "reject" and fragment in res.reason, res
    assert not any(c[0] in ("commit", "push") for c in env.git_calls)
    assert not any(c[:2] == ("pr", "create") for c in env.gh_calls)
    assert env.verify_calls == [] and not env.worktree.exists()
    assert ("branch", "-D", "opencode/packages-loop-agentflow-loop-calc") in env.git_calls
    return res


def test_extra_changed_file_is_reject(env):
    env.status = f"?? {TEST}\n M {MOD}\n"
    rejected(env, "changes existing file")


def test_second_new_file_and_conftest_and_leftover_config_are_rejects(env):
    env.status = f"?? {TEST}\n?? packages/loop/tests_loop/test_b.py\n"
    rejected(env, "2 new files")
    env.status = f"?? {TEST}\n?? packages/loop/tests_loop/conftest.py\n"
    rejected(env, "conftest/fixture/__init__")
    env.status = f"?? {TEST}\n?? opencode.json\n"
    rejected(env, "leftover opencode.json")


def test_no_file_written_is_reject(env):
    env.status = ""
    rejected(env, "no new test file added")


def test_security_hit_is_reject_before_any_test_execution(env):
    env.test_text = GOOD + "import subprocess\n"
    rejected(env, "imports subprocess")
    assert env.pytests == []


def test_tautological_and_sleeping_files_are_rejects_without_running_them(env):
    env.test_text = "def test_x():\n    pass\n"
    rejected(env, "no assertions")
    env.test_text = GOOD + "import time\ndef test_s():\n    time.sleep(1)\n    assert 1 == 1 + 0\n"
    rejected(env, "calls sleep")
    assert env.pytests == []


def test_failing_run_and_failing_reverse_order_are_rejects(env):
    env.pytest_rc = 1
    rejected(env, "fail against worktree code")
    env.pytest_rc = 0
    base = env.pytest

    def reverse_fails(worktree, args):
        rc, out = base(worktree, args)
        return (1, out) if args[0].endswith("test_neg") else (rc, out)

    env.pytest = reverse_fails
    rejected(env, "reversed order")


def test_surviving_mutant_is_reject(env):
    env.mutant_survives = True
    rejected(env, "mutation check failed")


def test_launcher_failure_is_fail_not_reject_and_does_not_count_toward_pause(env):
    env.launch_ok = False
    res = env.run()
    assert res.outcome == "fail" and "launcher failed" in res.reason
    assert ctl.load_state(env.state).get("rejects", 0) == 0
    assert not env.worktree.exists()


def test_launcher_refusal_is_a_skip_with_a_ledger_row_and_cleanup(env):
    seams = env.seams()
    seams.launch = lambda *a: SimpleNamespace(ok=False, reason=opencode_agent.USAGE_REFUSED,
                                             output_tail="REFUSED MODEL TEXT")
    res = step.run_pass(env.settings, NOW, seams=seams, repo=env.root)
    assert res.outcome == "skip"
    (row,) = env.ledger()
    assert row["outcome"] == "skip" and row["lane"] is True
    assert row["output_len"] == len("REFUSED MODEL TEXT") and "REFUSED MODEL TEXT" not in json.dumps(row)
    assert not env.worktree.exists() and env.releases == ["lease-1"]
    assert ("branch", "-D", "opencode/packages-loop-agentflow-loop-calc") in env.git_calls
    assert ctl.count_today(ctl.read_lane_rows(env.settings), NOW) == 0     # not a counted run


def test_three_consecutive_rejects_pause_and_alert_once(env):
    env.test_text = "def test_x():\n    pass\n"
    for _ in range(3):
        assert env.run().outcome == "reject"
    assert ctl.is_paused(env.state)
    assert len([m for m in env.mails if "auto-paused" in m]) == 1
    paused = env.run()
    assert paused.outcome == "skip" and "paused" in paused.reason
    assert len([m for m in env.mails if "auto-paused" in m]) == 1
    ctl.resume(env.state)
    assert not ctl.is_paused(env.state) and ctl.load_state(env.state)["rejects"] == 0


def test_an_accept_resets_the_reject_streak(env):
    env.test_text = "def test_x():\n    pass\n"
    env.run()
    env.run()
    env.test_text = GOOD
    assert env.run().outcome == "accept"
    assert ctl.load_state(env.state)["rejects"] == 0
    env.test_text = "def test_x():\n    pass\n"
    env.run()
    assert not ctl.is_paused(env.state)


# ---- cleanup and leases -------------------------------------------------------------------
def test_cleanup_and_lease_release_after_an_exception(env):
    env.launch_raises = True
    res = env.run()
    assert res.outcome == "fail" and res.reason == "error: RuntimeError"
    assert not env.worktree.exists()
    assert env.releases == ["lease-1"]
    assert not (env.state / "opencode" / "lane.lock").exists()
    assert env.ledger()[0]["outcome"] == "fail"


def test_windows_leftover_is_retried_then_pruned_and_reported(env):
    env.remove_fails = True
    res = env.run()
    assert res.outcome == "accept" and res.leftover == str(env.worktree)
    assert env.sleeps == [20, 20]
    removes = [c for c in env.git_calls if c[:2] == ("worktree", "remove")]
    assert len(removes) == 3
    assert ("worktree", "prune") in env.git_calls
    assert any("leftover" in m and str(env.worktree) in m for m in env.mails)
    assert env.ledger()[0]["leftover"] == str(env.worktree)


def test_cleanup_never_touches_paths_outside_worktrees(env):
    outside = env.root.parent / "elsewhere"
    outside.mkdir()
    assert step.cleanup_worktree(env.seams(), env.root, outside) == str(outside)
    assert not any(c[:2] == ("worktree", "remove") for c in env.git_calls)


def test_existing_worktree_path_is_skipped_not_overwritten(env):
    env.worktree.mkdir(parents=True)
    res = env.run()
    assert res.reason == "worktree path exists"
    assert env.launches == [] and env.worktree.exists()


# ---- pulse hook, controls and doctor -------------------------------------------------------
def test_pulse_hook_is_a_no_op_when_off_and_detaches_when_on(env):
    calls = []
    env.settings.opencode["lane"]["enabled"] = False
    hook = lambda: step.opencode_lane_step(env.settings, NOW, seams=env.seams(),    # noqa: E731
                                           repo=env.root, spawn=lambda: calls.append(1))
    assert hook() is False
    env.settings.opencode["lane"]["enabled"] = True
    assert hook() is True
    ctl.pause(env.state)
    assert hook() is False
    assert calls == [1]


def test_pulse_hook_needs_rung_three_and_no_live_lock(tmp_path):
    e = Env(tmp_path, lane={"rung": 2})
    calls = []
    assert step.opencode_lane_step(e.settings, NOW, spawn=lambda: calls.append(1)) is False
    e2 = Env(tmp_path / "x")
    (e2.state / "opencode" / "lane.lock").write_text(
        json.dumps({"pid": 4242, "ts": time.time()}), encoding="utf-8")
    seams = e2.seams()
    seams.pid_alive = lambda pid: True
    assert step.opencode_lane_step(e2.settings, NOW, seams=seams, repo=e2.root,
                                   spawn=lambda: calls.append(1)) is False
    assert calls == []


def test_pulse_hook_inline_mode_runs_one_pass(env):
    assert step.opencode_lane_step(env.settings, NOW, seams=env.seams(), repo=env.root,
                                   spawn=False) is True


def test_doctor_rows_show_state_counts_and_pause(env):
    env.run()
    ok, text = ctl.checks(env.settings, datetime.now())[0]
    assert ok and "enabled, running" in text and "open PRs 0/3" in text
    assert "usage 6%" in text and "reject rate 0/1" in text and "last pass 20" in text
    ctl.pause(env.state)
    ok, text = ctl.checks(env.settings, datetime.now())[0]
    assert not ok and "PAUSED" in text


def test_lock_helpers(tmp_path):
    t0 = time.time()
    assert ctl.acquire_lock(tmp_path, t0, 10, lambda p: True)
    assert not ctl.acquire_lock(tmp_path, t0 + 1, 11, lambda p: True)
    assert ctl.acquire_lock(tmp_path, t0 + 2, 12, lambda p: False)   # dead holder cleared
    ctl.release_lock(tmp_path)
    assert ctl.acquire_lock(tmp_path, t0 + 3, 13, lambda p: True)


# ---- WP2b review fixes ------------------------------------------------------------------
class FakeTimer:
    def __init__(self, seconds, fn):
        self.seconds, self.fn, self.started, self.cancelled = seconds, fn, False, False

    def start(self):
        self.started = True

    def cancel(self):
        self.cancelled = True

    def fire(self):
        self.fn()


def hook(e, calls, seams=None, **kw):
    return step.opencode_lane_step(e.settings, NOW, seams=seams or e.seams(), repo=e.root,
                                   spawn=lambda: calls.append(1), **kw)


def write_lock(e, pid=4242, ts=None):
    (e.state / "opencode" / "lane.lock").write_text(
        json.dumps({"pid": pid, "ts": time.time() if ts is None else ts}), encoding="utf-8")


# (2) stale-lock recovery in the pulse pre-check
def test_precheck_killed_child_stale_lock_does_not_wedge_the_pulse(env):
    write_lock(env)
    seams = env.seams()
    seams.pid_alive = lambda pid: False                       # the child was killed
    calls = []
    assert hook(env, calls, seams) is True and calls == [1]


def test_precheck_live_child_lock_blocks_spawn(env):
    write_lock(env)
    seams = env.seams()
    seams.pid_alive = lambda pid: True
    calls = []
    assert hook(env, calls, seams) is False and calls == []


def test_precheck_lock_from_before_boot_is_stale(env, monkeypatch):
    write_lock(env, ts=time.time() - 120)
    monkeypatch.setattr(ctl, "boot_time", lambda: time.time() - 60)    # rebooted since
    seams = env.seams()
    seams.pid_alive = lambda pid: True                         # the pid number was reused
    calls = []
    assert hook(env, calls, seams) is True


def test_without_psutil_a_pid_is_not_assumed_alive_forever(env, monkeypatch):
    monkeypatch.setattr(ctl, "_psutil", lambda: None)
    assert ctl.pid_state(4242) is None                         # unknown, not "alive"
    seams = env.seams()
    seams.pid_alive = None
    calls = []
    write_lock(env)                                            # fresh: held (cannot tell)
    assert hook(env, calls, seams) is False
    write_lock(env, ts=time.time() - ctl.LOCK_MAX_AGE_S - 5)   # older than the wall-clock bound
    assert hook(env, calls, seams) is True and calls == [1]


def test_create_time_aware_pid_check(monkeypatch):
    class Proc:
        def __init__(self, pid):
            self.pid = pid

        def create_time(self):
            return 5000.0

    fake = SimpleNamespace(pid_exists=lambda pid: True, Process=Proc, boot_time=lambda: 0.0)
    monkeypatch.setattr(ctl, "_psutil", lambda: fake)
    assert ctl.pid_state(7, 4000.0) is False                   # born after the lock: reused
    assert ctl.pid_state(7, 4999.0) is True                    # born with/just after: the holder
    assert ctl.pid_state(7, 6000.0) is True


def test_unreadable_lock_is_stale_and_state_names(env):
    assert ctl.lock_state(env.state, time.time()) == "free"
    lock = env.state / "opencode" / "lane.lock"
    lock.write_text("not json", encoding="utf-8")
    assert ctl.lock_state(env.state, time.time()) == "held"      # young: still being written
    old = time.time() - 2 * ctl.LOCK_GRACE_S
    os.utime(lock, (old, old))
    assert ctl.lock_state(env.state, time.time()) == "stale"


# (3) open PR counting fails closed and counts only open lane PRs
def test_open_pr_count_lists_open_state_with_a_prefix_filter(env):
    env.prs = [{"number": n, "state": "OPEN", "headRefName": f"opencode/m{n}", "title": "t"}
               for n in range(3)]
    res = env.run()
    assert res.reason == "open lane PRs at cap (3/3)"
    args = next(c for c in env.gh_calls if c[:2] == ("pr", "list"))
    assert args[args.index("--state") + 1] == "open"


def test_open_pr_list_at_the_limit_fails_closed(env):
    env.prs = [{"number": n, "state": "OPEN", "headRefName": f"feat/x{n}", "title": "t"}
               for n in range(step.PR_LIST_LIMIT)]            # may hide more lane PRs
    res = env.run()
    assert res.outcome == "skip" and "fail closed" in res.reason
    assert env.launches == []
    n, _ = step.count_open_lane_prs(step.Seams(gh=lambda cwd, *a: (0, "not json")), env.root)
    assert n is None


# (5) pulse pre-check caps, TTL cache, spawn throttle
def test_precheck_does_not_spawn_at_the_open_pr_cap_and_caches_the_count(env):
    env.prs = [{"number": n, "state": "OPEN", "headRefName": f"opencode/m{n}", "title": "t"}
               for n in range(3)]
    calls = []
    assert hook(env, calls) is False and hook(env, calls) is False
    assert calls == []
    assert len([c for c in env.gh_calls if c[:2] == ("pr", "list")]) == 1     # TTL cache
    env.prs = []
    st = ctl.load_state(env.state)
    st["open_prs_ts"] -= ctl.PR_COUNT_TTL_S + 1                               # cache expired
    ctl.save_state(env.state, st)
    assert hook(env, calls) is True and calls == [1]


def test_precheck_gh_failure_fails_closed_and_is_not_retried_every_pulse(env):
    env.gh = lambda cwd, *a: (env.gh_calls.append(a) or (1, ""))
    calls = []
    assert hook(env, calls) is False and hook(env, calls) is False and calls == []
    assert len(env.gh_calls) == 1


def test_precheck_respects_the_daily_cap_without_calling_gh(env):
    rows = [{"ts": NOW.strftime("%Y-%m-%d") + "T01:00:00", "agent": "opencode", "lane": True,
             "task": f"lane:{i}", "outcome": "accept"} for i in range(4)]
    env.settings.ledger_file.write_text("\n".join(json.dumps(r) for r in rows) + "\n",
                                           encoding="utf-8")
    calls = []
    assert hook(env, calls) is False and calls == [] and env.gh_calls == []


def test_precheck_spawn_is_throttled(env):
    calls = []
    assert hook(env, calls) is True
    assert hook(env, calls) is False and calls == [1]
    st = ctl.load_state(env.state)
    st["last_spawn_ts"] -= ctl.SPAWN_MIN_INTERVAL_S + 1
    ctl.save_state(env.state, st)
    assert hook(env, calls) is True and calls == [1, 1]


# (5) wall clock and cooperative pause
def test_wall_clock_bound_is_timeout_plus_phases_capped():
    assert step.wall_clock_bound({"timeout_s": 600}) == 600 + 60 * step.PHASE_COUNT
    assert step.wall_clock_bound({"timeout_s": 99999}) == ctl.WALL_CLOCK_CAP_S == 2700


def test_timer_expiry_during_the_launcher_kills_the_tree_and_rejects_wall_clock(env):
    timers, kills = [], []
    seams = env.seams()
    seams.timer = lambda sec, fn: timers.append(FakeTimer(sec, fn)) or timers[-1]
    seams.kill_tree = lambda: kills.append(1)
    real = seams.launch

    def slow_launch(settings, repo, worktree, prompt):
        timers[0].fire()                          # the deadline passes while the model runs
        return real(settings, repo, worktree, prompt)

    seams.launch = slow_launch
    res = step.run_pass(env.settings, NOW, seams=seams, repo=env.root)
    assert (res.outcome, res.reason) == ("reject", "wall-clock")
    assert kills == [1] and timers[0].started and timers[0].cancelled
    assert timers[0].seconds == step.wall_clock_bound(
        opencode_agent.normalise_config(env.settings.opencode))
    assert not any(c[0] == "push" for c in env.git_calls) and env.gh_calls[-1][:2] != ("pr", "create")
    (row,) = env.ledger()
    assert row["outcome"] == "reject" and row["reason"] == "wall-clock"
    assert not env.worktree.exists() and env.releases == ["lease-1"]


def test_clock_past_the_bound_is_checked_between_phases(env):
    seams = env.seams()
    ticks = iter([0.0] + [10 ** 6] * 200)
    seams.clock = lambda: next(ticks)
    seams.timer = lambda sec, fn: FakeTimer(sec, fn)
    res = step.run_pass(env.settings, NOW, seams=seams, repo=env.root)
    assert (res.outcome, res.reason) == ("reject", "wall-clock")
    assert env.launches == [] and not env.worktree.exists()


def test_pause_stops_a_running_child_at_the_next_phase_boundary(env):
    seams = env.seams()
    real = seams.launch

    def launch_then_pause(settings, repo, worktree, prompt):
        out = real(settings, repo, worktree, prompt)
        ctl.pause(env.state)                      # `lane pause` while the model was running
        return out

    seams.launch = launch_then_pause
    res = step.run_pass(env.settings, NOW, seams=seams, repo=env.root)
    assert res.outcome == "skip" and res.reason.startswith("paused mid-run")
    assert env.pytests == [] and not any(c[0] == "push" for c in env.git_calls)
    assert not env.worktree.exists() and env.releases == ["lease-1"]
    assert "COOPERATIVE" in ctl.pause.__doc__.upper()
    assert ctl.load_state(env.state).get("rejects", 0) == 0     # a pause is not a REJECT


# (6) reasons are truncated and scrubbed before mail / ledger
def test_reasons_are_truncated_and_scrubbed():
    settings = SimpleNamespace(secrets_file=None)
    long = step._clean(settings, "imports " + "a" * 400)
    assert len(long) <= 160
    leaked = step._clean(settings, "kwarg sk-" + "A1b2C3d4" * 6)
    assert "A1b2C3d4A1b2C3d4" not in leaked


def test_model_derived_reject_reason_is_bounded_in_ledger_and_mail(env):
    env.status = "?? packages/loop/tests_loop/test_" + "x" * 400 + ".py\n"   # model-chosen name
    res = env.run()
    assert res.outcome == "reject" and len(res.reason) <= 160
    (row,) = env.ledger()
    assert len(row["reason"]) <= 160
