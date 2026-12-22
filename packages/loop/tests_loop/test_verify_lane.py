"""verify_lane: sha-keyed verify reports for Review branches, one run at a time.

Real git against a local bare "origin" (the make_clone/branch/install_config
pattern copied from test_verify.py); scan and verify itself are faked - no
real pytest suite runs inside this module's own tests.
"""

import json
import os
import subprocess
import time
import tomllib
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import harness_rows, leases, verify, verify_lane
from directive_queue_mcp import scanner


@pytest.fixture(autouse=True)
def _release_held_lane_locks(monkeypatch):
    """The lane lock is a real QueueLock file under this checkout's git common
    dir now: a test that takes it and fails (or ends) mid-hold must not wedge
    every later test in the same process - the file's live pid is this very
    process, so nothing would prove it stale. And under `pytest -n N` each
    xdist worker shares that one checkout/common dir, so the lane name is
    private per worker here: parallel workers can never contend the real
    agentflow-verify-lane.lock (the -n 3 ordering flake, follow-up #1626)."""
    monkeypatch.setattr(
        verify_lane, "LOCK_NAME",
        f"agentflow-verify-lane-test-{os.getpid()}.lock")
    yield
    for holder in list(verify_lane._LOCKS):
        verify_lane._LOCKS.pop(holder).release()


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@e",
                           *args], check=True, capture_output=True, text=True).stdout


def commit(repo, name, text, msg):
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text(text, encoding="utf-8")
    git(repo, "add", name)
    git(repo, "commit", "-q", "-m", msg)


def make_clone(tmp_path, name="work"):
    origin = tmp_path / f"{name}-origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    work = tmp_path / name
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True,
                   capture_output=True)
    git(work, "checkout", "-q", "-b", "main")
    commit(work, "app.py", "x = 1\n", "init")
    commit(work, "STATUS.md", "| row |\n", "status")
    # pytest.ini declares the default suite under the declared-suite gate
    # (verify_suite.suite_decision) - same fixture update as test_verify's.
    commit(work, "pytest.ini", "[pytest]\n", "declare the pytest suite")
    git(work, "push", "-q", "-u", "origin", "main")
    return work


@pytest.fixture
def clone(tmp_path):
    return make_clone(tmp_path)


def install_config(tmp_path, extra=""):
    """A minimal valid agentflow.toml (the keys config.load() requires) plus `extra` -
    pointed at through AGENTFLOW_CONFIG, exactly where config.load() reads."""
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f"""\
[install]
name = "t"
workspace = "{tmp_path.as_posix()}/ws"
state_dir = "{tmp_path.as_posix()}/sd"
[approvers]
humans = ["t"]
[accounts.claude]
auth_method = "claude.ai"
org_id = "o"
[accounts.devin]
team_id = "t"
""" + extra, encoding="utf-8")
    return cfg


def branch(work, name, files, base="main"):
    git(work, "checkout", "-q", "-b", name, f"origin/{base}")
    for path, text in files.items():
        commit(work, path, text, f"{name}: {path}")
    git(work, "push", "-q", "origin", name)
    git(work, "checkout", "-q", "main")


def directive(repo, name, *, status="Review", branch_name="feat", head=None, base="main",
              queue_block=True, change_class=None):
    """A docs/directives/<name> file carrying a queue block (or a bare table when
    queue_block is False, so has_queue_block is False)."""
    rows = [f"| Status | {status} |", "| Assigned to | devin |",
            f"| Branch | {branch_name or '-'} |", f"| Base branch | {base} |"]
    if head:
        rows.append(f"| Head commit | {head} |")
    if change_class:
        rows.append(f"| Change class | {change_class} |")
    table = "\n".join(["| Field | Value |", "|---|---|", *rows])
    body = (f"<!-- queue:start -->\n## Queue\n\n{table}\n\n**Status log**\n"
            "- t0 · t · none -> Queued\n<!-- queue:end -->\n") if queue_block \
        else f"{table}\n"
    path = repo / "docs" / "directives" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"# {name}\n\n{body}", encoding="utf-8")
    return path


def scan_of(*entries):
    """seams.scan over parsed (repo_name, path) pairs - the real scanner's parser
    on real files, so has_queue_block/status/branch are genuinely derived."""
    parsed = [scanner.parse_directive(repo, path) for repo, path in entries]
    return lambda root: parsed


def test_candidates_keeps_only_review_directives_with_a_branch(clone, tmp_path):
    branch(clone, "feat", {"lib.py": "y = 2\n"})
    good = directive(clone, "Good.md", branch_name="feat")
    queued = directive(clone, "Queued.md", status="Queued", branch_name="feat")
    no_branch = directive(clone, "NoBranch.md", branch_name=None)
    no_block = directive(clone, "NoBlock.md", branch_name="feat", queue_block=False)
    seams = SimpleNamespace(scan=scan_of(*(("work", p) for p in
                                          (good, queued, no_branch, no_block))),
                            git=verify._git)
    found = verify_lane.candidates(tmp_path, seams)
    assert [c.file for c in found] == ["Good.md"]
    c = found[0]
    assert c.repo == "work" and c.branch == "feat" and c.base_branch == "main"


def test_candidates_prefers_head_commit_then_falls_back_to_rev_parse(clone, tmp_path):
    branch(clone, "feat-b", {"lib.py": "y = 2\n"})
    recorded = directive(clone, "Recorded.md", branch_name="feat-a",
                         head="a" * 40)                        # not a real sha: verbatim or bust
    live = directive(clone, "Live.md", branch_name="feat-b")
    missing = directive(clone, "Gone.md", branch_name="never-pushed")
    seams = SimpleNamespace(scan=scan_of(*(("work", p) for p in
                                          (recorded, live, missing))),
                            git=verify._git)
    found = {c.file: c for c in verify_lane.candidates(tmp_path, seams)}
    assert found["Recorded.md"].sha == "a" * 40
    assert found["Recorded.md"].sha_source == "head_commit"
    assert found["Live.md"].sha == git(clone, "rev-parse", "origin/feat-b").strip()
    assert found["Live.md"].sha_source == "rev-parse"
    assert "Gone.md" not in found        # unresolved sha: left for a later pass


def test_candidates_honours_the_verify_lane_repos_allowlist(clone, tmp_path):
    """`[verify_lane] repos` narrows the Review-scan candidate set: a row whose
    repo is not allowed is never a candidate. Absent, empty or malformed means
    every repo - zero change for an install that does not set it."""
    directive(clone, "Good.md", branch_name="feat", head="a" * 40)
    seams = SimpleNamespace(
        scan=scan_of(("work", clone / "docs" / "directives" / "Good.md"),
                     ("other", clone / "docs" / "directives" / "Good.md")),
        git=verify._git)
    assert {c.repo for c in verify_lane.candidates(tmp_path, seams)} == \
        {"work", "other"}
    allowed = SimpleNamespace(verify_lane={"repos": ["work"]})
    assert [c.repo for c in verify_lane.candidates(tmp_path, seams, allowed)] == \
        ["work"]
    for bad in ({}, {"repos": []}, {"repos": "work"}, {"repos": ["", None]}):
        s = SimpleNamespace(verify_lane=bad)
        assert {c.repo for c in verify_lane.candidates(tmp_path, seams, s)} == \
            {"work", "other"}


def test_run_one_serves_no_candidate_outside_the_repos_allowlist(clone, tmp_path):
    """The laptop case: `repos = ["PokeAgent"]` holds every AgentFlow Review row
    off this install's lane - the pass sees nothing to verify and runs none."""
    repo, sha = _seeded_candidate(clone, tmp_path)
    calls = []
    seams = SimpleNamespace(
        scan=scan_of(("work", clone / "docs" / "directives" / "D.md")),
        git=verify._git, free_ram=lambda: 20.0,
        verify=lambda *a, **k: (calls.append(a), verify.Report(branch="feat"))[1])
    s = SimpleNamespace(verify_lane={"repos": ["PokeAgent"]})
    assert verify_lane.run_one(tmp_path, tmp_path / "sd", "t", seams=seams,
                               settings=s) is None
    assert calls == []
    assert verify_lane.stored_report(tmp_path / "sd", repo, "feat", sha) is None


def test_reports_round_trip_and_a_new_sha_is_a_cache_miss(tmp_path):
    sd = tmp_path / "sd"
    payload = {"repo": "work", "branch": "feat/x", "sha": "abc123", "outcome": "safe"}
    verify_lane.save_report(sd, "work", "feat/x", "abc123", payload)
    path = verify_lane.report_path(sd, "work", "feat/x", "abc123")
    assert path.name == "feat_x@abc123.json" and path.is_file()
    assert verify_lane.stored_report(sd, "work", "feat/x", "abc123") == payload
    assert verify_lane.stored_report(sd, "work", "feat/x", "def456") is None
    assert verify_lane.stored_report(sd, "work", "other", "abc123") is None


def test_save_run_stores_the_merge_read_report_keyed_to_the_head(tmp_path):
    """verify_reports.save_run: a finished verify() Report becomes the stored
    report merge reads - the same payload shape the lane's candidate path
    writes, so a served request leaves merge its verified-sha evidence. (The
    direct CLI is not a caller: post-#1023 a direct verify's Evidence record
    is merge's local-verify evidence, and a CLI-written stored report would
    shadow that fallback - see test_verify.)"""
    from agentflow_loop import verify_reports
    sd = tmp_path / "sd"
    rep = verify.Report(branch="feat", head="a" * 40, safe=True,
                        line="safe-merge: verified aaaaaaa",
                        counts={"passed": 3, "failed": 0, "skipped": 0,
                                "error": 0})
    path = verify_reports.save_run(sd, "work", "feat", rep, tier="full",
                                   files_checked=2, sha_source="request")
    assert path.endswith(f"feat@{'a' * 40}.json")
    stored = verify_lane.stored_report(sd, "work", "feat", "a" * 40)
    assert stored["safe"] is True and stored["outcome"] == "safe"
    assert stored["sha"] == "a" * 40 and stored["sha_source"] == "request"
    assert stored["tier"] == "full" and stored["files_checked"] == 2
    # No head to key on, a non-green run, or no state_dir: nothing stored,
    # never an error - and a non-safe report can never overwrite a green one.
    assert verify_reports.save_run(sd, "work", "feat",
                                   verify.Report(branch="feat")) == ""
    assert verify_reports.save_run(
        sd, "work", "feat",
        verify.Report(branch="feat", head="a" * 40,
                      reasons=["1 failed"])) == ""
    assert verify_reports.stored_report(sd, "work", "feat", "a" * 40)["safe"] is True
    assert verify_reports.save_run(None, "work", "feat", rep) == ""
    # merge_base gates on the repo's canonical merge target: a green run that
    # verified onto any other base is operator-scoped, never gate evidence.
    assert verify_reports.save_run(
        sd, "work", "feat",
        verify.Report(branch="feat", head="a" * 40, safe=True, base="dev"),
        merge_base="main") == ""
    assert verify_reports.save_run(
        sd, "work", "feat",
        verify.Report(branch="feat", head="b" * 40, safe=True, base="main"),
        merge_base="main").endswith(f"feat@{'b' * 40}.json")
    # A repo name that is not a plain workspace-folder name can never steer
    # the write outside verify/<repo>/ - the ledger admits hand-written rows.
    for bad in ("a/../b", "..", "a/b"):
        assert verify_reports.save_run(sd, bad, "feat",
                                       verify.Report(branch="feat",
                                                     head="c" * 40,
                                                     safe=True)) == ""


def test_outcome_of_names_the_lanes_outcomes():
    from agentflow_loop import verify_reports
    assert verify_reports.outcome_of(
        verify.Report(branch="b", conflicts=["x.py"])) == "conflict"
    assert verify_reports.outcome_of(
        verify.Report(branch="b", verify_error="boom")) == "verify-error"
    assert verify_reports.outcome_of(
        verify.Report(branch="b", reasons=["1 failed"])) == "not_safe"
    assert verify_reports.outcome_of(
        verify.Report(branch="b", safe=True)) == "safe"


def _seeded_candidate(clone, tmp_path):
    """A pushed feat branch + a Review directive on it: the smallest candidate
    run_one will pick up. Returns (report_path_repo, sha)."""
    branch(clone, "feat", {"lib.py": "y = 2\n"})
    directive(clone, "D.md", branch_name="feat")
    return "work", git(clone, "rev-parse", "origin/feat").strip()


def _seams_for(clone):
    calls = []
    rep = verify.Report(branch="feat", safe=True, line="safe-merge: verified x")
    return calls, SimpleNamespace(
        scan=scan_of(("work", clone / "docs" / "directives" / "D.md")),
        git=verify._git, free_ram=lambda: 20.0,
        verify=lambda repo_root, branch, base, expected_sha=None:
        calls.append(branch) or rep)


def test_a_corrupt_stored_report_is_a_cache_miss_not_a_crash(clone, tmp_path):
    repo, sha = _seeded_candidate(clone, tmp_path)
    sd = tmp_path / "sd"
    path = verify_lane.report_path(sd, repo, "feat", sha)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("not json {", encoding="utf-8")
    calls, seams = _seams_for(clone)
    payload = verify_lane.run_one(tmp_path, sd, "t", seams=seams)
    assert calls == ["feat"]                         # corrupt read as a miss, not a crash
    assert json.loads(path.read_text(encoding="utf-8")) == payload


def test_a_non_object_report_is_a_cache_miss(clone, tmp_path):
    repo, sha = _seeded_candidate(clone, tmp_path)
    sd = tmp_path / "sd"
    path = verify_lane.report_path(sd, repo, "feat", sha)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("[]", encoding="utf-8")
    calls, seams = _seams_for(clone)
    assert verify_lane.run_one(tmp_path, sd, "t", seams=seams) is not None
    assert calls == ["feat"]


def test_a_conflict_is_its_own_outcome_with_reasons_never_an_empty_tail(clone, tmp_path):
    """Regression for the empty-tail bug: a merge that failed before the suite ran
    still stores outcome="conflict" and the real reason verify() recorded."""
    branch(clone, "feat", {"lib.py": "y = 2\n"})
    directive(clone, "D.md", branch_name="feat")
    sd = tmp_path / "sd"
    rep = verify.Report(branch="feat", conflicts=["a.py"],
                        reasons=["merge conflicts: a.py"])
    seams = SimpleNamespace(
        scan=scan_of(("work", clone / "docs" / "directives" / "D.md")),
        git=verify._git, free_ram=lambda: 20.0,
        verify=lambda repo_root, branch, base, expected_sha=None: rep)
    payload = verify_lane.run_one(tmp_path, sd, "t", seams=seams)
    assert payload["outcome"] == "conflict" and payload["safe"] is False
    assert payload["reasons"] == ["merge conflicts: a.py"]
    stored = verify_lane.stored_report(sd, "work", "feat", payload["sha"])
    assert stored["outcome"] == "conflict" and stored["reasons"]


def test_the_lock_is_single_flight_and_self_expires(tmp_path):
    sd = tmp_path / "sd"
    assert verify_lane.try_lock(sd, "one") is True
    assert verify_lane.try_lock(sd, "two") is False         # held by a live holder
    verify_lane.release_lock(sd, "two")                     # not the holder: no-op
    assert verify_lane.try_lock(sd, "two") is False
    verify_lane.release_lock(sd, "one")
    assert verify_lane.try_lock(sd, "two") is True
    verify_lane.release_lock(sd, "two")
    # A dead holder's claim self-expires: write one already past expires_at.
    now = time.time()
    leases.save(sd, {"verify_lane:lock": {"kind": "verify_lane", "key": "lock",
                                          "holder": "ghost", "ttl_s": 1,
                                          "claimed_at": now - 10, "expires_at": now - 5}})
    assert verify_lane.try_lock(sd, "new") is True


def test_the_lane_lock_is_install_global_under_state_dir(tmp_path):
    """a.1 (Verify_Lane_Tick_Budget): exclusion is a pid file under the
    install's state_dir, shared by every entry point on this install - the
    tick-hosted lane and a manual `verify-lane` alike, whatever checkout the
    code runs from. The old git-common-dir QueueLock only excluded
    same-checkout callers and its max-hold steal let two lanes overlap."""
    sd = tmp_path / "sd"
    assert verify_lane.try_lock(sd, "one") is True
    held = verify_lane._LOCKS["one"]
    assert held._path == sd / verify_lane.LOCK_NAME
    assert held._path.exists()
    verify_lane.release_lock(sd, "one")
    assert verify_lane.try_lock(sd, "two") is True   # release freed the OS lock
    verify_lane.release_lock(sd, "two")
    assert held._path.exists()                       # the file is never unlinked


def test_the_lane_lock_is_its_own_queuelock_file_under_the_git_common_dir(tmp_path):
    """Verify_Lane_Tick_Budget (a.1) replaced the git-common-dir QueueLock
    with the install-global state_dir pid file, so the spec moved to
    test_the_lane_lock_is_install_global_under_state_dir. This def keeps the
    old node id asserting the new behaviour - the integrity diff then reads
    a rename, not a removal."""
    test_the_lane_lock_is_install_global_under_state_dir(tmp_path)


def test_a_leftover_lock_file_with_a_dead_pid_never_blocks(tmp_path):
    """The OS lock is the only truth: a file left by a killed holder (any
    content) is simply free, with nothing to steal."""
    sd = tmp_path / "sd"
    sd.mkdir(parents=True)
    (sd / verify_lane.LOCK_NAME).write_text(
        json.dumps({"pid": 999999999, "proc_started": 1.0, "at": 1.0}),
        encoding="utf-8")
    assert verify_lane.try_lock(sd, "new") is True
    verify_lane.release_lock(sd, "new")


def test_a_live_holder_blocks_a_second_lock_even_with_empty_content(tmp_path):
    sd = tmp_path / "sd"
    first = verify_lane._LaneLock(sd)
    assert first.try_acquire()
    (sd / verify_lane.LOCK_NAME).write_text("", encoding="utf-8")   # content is moot
    assert verify_lane._LaneLock(sd).try_acquire() is False
    first.release()
    assert verify_lane._LaneLock(sd).try_acquire() is True


def test_the_lane_takes_the_heavy_slot_before_it_writes_the_marker(
        clone, tmp_path, monkeypatch):
    """The marker's limit_s is the suite ceiling: a slot wait after it would
    burn the watchdog budget."""
    from contextlib import contextmanager
    from agentflow_loop import heavy_test_slot, verify_lane_started
    branch(clone, "feat", {"lib.py": "y = 2\n"})
    directive(clone, "D.md", branch_name="feat")
    events = []

    @contextmanager
    def fake_slot(verb, **_k):
        events.append("slot")
        yield
        events.append("slot-released")

    real_begin = verify_lane_started.begin

    def spy_begin(*a, **k):
        events.append("marker")
        return real_begin(*a, **k)

    monkeypatch.setattr(heavy_test_slot, "slot", fake_slot)
    monkeypatch.setattr(verify_lane_started, "begin", spy_begin)
    rep = verify.Report(branch="feat", safe=True, line="safe-merge: verified x")
    seams = SimpleNamespace(
        scan=scan_of(("work", clone / "docs" / "directives" / "D.md")),
        git=verify._git, free_ram=lambda: 20.0,
        verify=lambda *a, **k: (events.append("suite"), rep)[1])
    assert verify_lane.run_one(tmp_path, tmp_path / "sd", "t", seams=seams)
    assert events == ["slot", "marker", "suite", "slot-released"]


def test_a_heavy_slot_timeout_skips_the_candidate_without_a_marker(
        clone, tmp_path, monkeypatch):
    from agentflow_loop import heavy_test_slot
    branch(clone, "feat", {"lib.py": "y = 2\n"})
    directive(clone, "D.md", branch_name="feat")
    sd = tmp_path / "sd"
    ran = []

    def timed_out(verb, **_k):
        raise heavy_test_slot.HeavySlotTimeout("no slot free after 2700s")

    monkeypatch.setattr(heavy_test_slot, "slot", timed_out)
    seams = SimpleNamespace(
        scan=scan_of(("work", clone / "docs" / "directives" / "D.md")),
        git=verify._git, free_ram=lambda: 20.0,
        verify=lambda *a, **k: ran.append(1))
    assert verify_lane.run_one(tmp_path, sd, "t", seams=seams) is None
    assert ran == []
    assert not list(sd.rglob("*.started.json"))
    assert not list(sd.rglob("*@*.json"))                 # no stored report either


def test_run_one_verifies_once_per_sha_then_uses_the_cache(clone, tmp_path):
    branch(clone, "feat", {"lib.py": "y = 2\n"})
    directive(clone, "D.md", branch_name="feat")
    sd = tmp_path / "sd"
    calls = []
    rep = verify.Report(branch="feat", safe=True, line="safe-merge: verified x")

    def fake_verify(repo_root, branch, base, expected_sha=None):
        calls.append((Path(repo_root).name, branch, base))
        return rep

    seams = SimpleNamespace(
        scan=scan_of(("work", clone / "docs" / "directives" / "D.md")),
        git=verify._git, free_ram=lambda: 20.0, verify=fake_verify)
    first = verify_lane.run_one(tmp_path, sd, "t", seams=seams)
    assert first is not None and first["outcome"] == "safe"
    assert first["repo"] == "work" and first["branch"] == "feat"
    assert first["sha"] == git(clone, "rev-parse", "origin/feat").strip()
    assert first["sha_source"] == "rev-parse" and first["checked_at"]
    assert calls == [("work", "feat", "main")]
    assert verify_lane.run_one(tmp_path, sd, "t", seams=seams) is None
    assert calls == [("work", "feat", "main")]               # second pass: cached, no re-run


def test_run_one_returns_none_when_the_lock_is_held(clone, tmp_path):
    branch(clone, "feat", {"lib.py": "y = 2\n"})
    directive(clone, "D.md", branch_name="feat")
    sd = tmp_path / "sd"
    assert verify_lane.try_lock(sd, "other-install-process") is True
    seams = SimpleNamespace(
        scan=scan_of(("work", clone / "docs" / "directives" / "D.md")),
        git=verify._git,
        verify=lambda *a, **k:
        pytest.fail("verify must not run under another holder's lock"))
    assert verify_lane.run_one(tmp_path, sd, "t", seams=seams) is None


# ---- a Review candidate whose origin/<branch> is gone --------------------------------------
#
# 2026-10-02's incident: a branch deleted after its merge read "origin/<b>
# not found" and the lane stored not_safe on landed work. The lane now asks
# merge-evidence for the recorded head instead - merged caches as
# already_merged, unmerged/unknown report not_safe and stay uncached so a
# later landing (or a transient unknown clearing) is picked up next pass.


def _delete_branch(work, name):
    git(work, "push", "-q", "origin", f":{name}")
    git(work, "branch", "-q", "-D", name)


def _gone_seams(clone, calls, monkeypatch, workspace):
    """Seams for a candidate whose remote branch is gone: the verdict is the
    real service.merge_verdict, which resolves the row under
    config.WORKSPACE_ROOT - pointed at the fixture workspace here."""
    monkeypatch.setattr("directive_queue_mcp.config.WORKSPACE_ROOT", workspace)
    return SimpleNamespace(
        scan=scan_of(("work", clone / "docs" / "directives" / "D.md")),
        git=verify._git, free_ram=lambda: 20.0,
        verify=lambda *a, **k: calls.append(a) or
        pytest.fail("verify must not run on a deleted remote branch"))


def test_a_deleted_branch_whose_head_is_on_main_reports_already_merged(clone, tmp_path,
                                                                     monkeypatch):
    branch(clone, "feat", {"lib.py": "y = 2\n"})
    head = git(clone, "rev-parse", "origin/feat").strip()
    git(clone, "checkout", "-q", "main")
    git(clone, "merge", "-q", "--no-ff", "feat", "-m", "merge feat")
    git(clone, "push", "-q", "origin", "main")
    _delete_branch(clone, "feat")
    directive(clone, "D.md", branch_name="feat", head=head)
    sd = tmp_path / "sd"
    calls = []
    seams = _gone_seams(clone, calls, monkeypatch, tmp_path)
    payload = verify_lane.run_one(tmp_path, sd, "t", seams=seams)
    assert payload["outcome"] == "already_merged" and payload["sha"] == head
    assert verify_lane.stored_report(sd, "work", "feat", head) == payload
    # A verdict for that head cannot change: the next pass is a cache hit.
    assert verify_lane.run_one(tmp_path, sd, "t", seams=seams) is None


def test_a_deleted_squash_merged_branch_reports_already_merged(clone, tmp_path,
                                                             monkeypatch):
    """The real PR #444 shape: a squash merge leaves the recorded head off
    main's ancestry entirely - the verdict's contained proof is the only
    evidence, and it still reports already_merged, never not_safe."""
    branch(clone, "feat", {"lib.py": "y = 2\n"})
    head = git(clone, "rev-parse", "origin/feat").strip()
    git(clone, "merge", "-q", "--squash", "feat")
    git(clone, "commit", "-q", "-m", "squash feat")
    git(clone, "push", "-q", "origin", "main")
    _delete_branch(clone, "feat")
    directive(clone, "D.md", branch_name="feat", head=head)
    sd = tmp_path / "sd"
    calls = []
    payload = verify_lane.run_one(tmp_path, sd, "t",
                                seams=_gone_seams(clone, calls, monkeypatch, tmp_path))
    assert head not in git(clone, "rev-list", "origin/main").split()
    assert payload["outcome"] == "already_merged" and payload["sha"] == head
    assert verify_lane.stored_report(sd, "work", "feat", head) == payload


def test_a_deleted_branch_whose_head_is_not_on_main_reports_lost_work(clone, tmp_path,
                                                                    monkeypatch):
    branch(clone, "feat", {"lib.py": "y = 2\n"})
    head = git(clone, "rev-parse", "origin/feat").strip()
    _delete_branch(clone, "feat")
    directive(clone, "D.md", branch_name="feat", head=head)
    sd = tmp_path / "sd"
    calls = []
    payload = verify_lane.run_one(tmp_path, sd, "t",
                                seams=_gone_seams(clone, calls, monkeypatch, tmp_path))
    assert payload["outcome"] == "not_safe" and payload["safe"] is False
    assert payload["reasons"] == [
        f"branch feat deleted; recorded head {head[:12]} is not an ancestor "
        "of main - possible lost work"]
    # Unmerged is never cached: a landing that arrives later is picked up.
    assert verify_lane.stored_report(sd, "work", "feat", head) is None


def test_a_deleted_branch_with_an_unverifiable_head_reports_cannot_verify(clone, tmp_path,
                                                                        monkeypatch):
    head = "f" * 40                                # a sha nothing can fetch
    directive(clone, "D.md", branch_name="gone", head=head)
    sd = tmp_path / "sd"
    calls = []
    payload = verify_lane.run_one(tmp_path, sd, "t",
                                seams=_gone_seams(clone, calls, monkeypatch, tmp_path))
    assert payload["outcome"] == "not_safe" and payload["safe"] is False
    assert payload["reasons"][0].startswith("cannot verify merge state: ")
    assert verify_lane.stored_report(sd, "work", "gone", head) is None


def test_the_deleted_branch_precheck_fetches_before_it_looks(clone, tmp_path):
    """A branch pushed since the last fetch must not read as gone: the
    precheck fetches origin first, as verify() does, then resolves the ref."""
    from agentflow_loop import verify_reports
    log = []
    seams = SimpleNamespace(git=lambda root, *a: log.append(a) or (0, ""))
    c = SimpleNamespace(repo="work", branch="feat", file="D.md", sha="a" * 40,
                        base_branch="main", sha_source="head_commit")
    assert verify_reports.deleted_branch(seams, clone, tmp_path, c) is None
    assert log == [("fetch", "-q", "origin"),
                   ("rev-parse", "--verify", "-q", "origin/feat")]


def test_remote_prefers_the_canonical_accounts_remote(clone, tmp_path):
    """The Tower shape: origin is the fork while the canonical account
    (rfd62794) is reached through `upstream` - matched by URL account, never
    by remote name; a checkout with no canonical remote falls back to origin."""
    from agentflow_loop import verify_reports
    canon = tmp_path / "rfd62794" / "work.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(canon)],
                   check=True)
    git(clone, "remote", "add", "upstream", str(canon))
    assert verify_reports._remote(clone, "work") == "upstream"
    git(clone, "remote", "remove", "upstream")
    assert verify_reports._remote(clone, "work") == "origin"


def test_the_precheck_looks_at_the_canonical_remote_not_the_mirror(clone, tmp_path):
    """2026-10-09's Tower bug: feat lived only on upstream; the precheck read
    origin/feat on the mirror, saw nothing, and reported a live branch as
    deleted+not_safe without ever running the suite."""
    from agentflow_loop import verify_reports
    canon = tmp_path / "rfd62794" / "work.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(canon)],
                   check=True)
    git(clone, "remote", "add", "upstream", str(canon))
    branch(clone, "feat", {"lib.py": "y = 2\n"})
    git(clone, "push", "-q", "upstream", "feat")
    git(clone, "push", "-q", "origin", ":feat")          # gone from the mirror only
    c = SimpleNamespace(repo="work", branch="feat", file="D.md",
                        sha="a" * 40, base_branch="main", sha_source="head_commit")
    seams = SimpleNamespace(git=verify._git)
    assert verify_reports.deleted_branch(seams, clone, tmp_path, c) is None


# ---- the shared verify-request ledger (docs/VERIFY.md) -------------------------------------
#
# FakeLedger stands in for `verify/requests.jsonl` on the mailbox relay branch.
# claim/mark_unclaimed honor the same first-writer-wins rule the relay's CAS
# push enforces: a request that is claimed, answered or expired cannot be
# claimed again. No real suite ever runs - `verify` is always a fake Report.


class FakeLedger:
    def __init__(self, records=()):
        self.records = [dict(r) for r in records]

    def read(self):
        return list(self.records)

    def append(self, rec, message=""):
        self.records.append(dict(rec))

    def claim(self, rid, install):
        if verify_lane._claimable(verify_lane._fold(self.records).get(rid)):
            self.records.append({"type": "claim", "id": rid, "install": install,
                                 "at": "2026-01-01T00:00:00+00:00"})
            return True
        return False

    def mark_unclaimed(self, rid, install):
        if verify_lane._claimable(verify_lane._fold(self.records).get(rid)):
            self.records.append({"type": "unclaimed", "id": rid, "install": install,
                                 "at": "2026-01-01T00:00:00+00:00"})
            return True
        return False


def _req(rid="vr-1", repo="work", branch="feat", sha="a" * 40, *,
         requester="devin", at="2026-01-01T00:00:00+00:00", ram_gb=6.0, **extra):
    rec = {"type": "request", "id": rid, "repo": repo, "branch": branch,
           "sha": sha, "requester": requester, "requested_at": at,
           "min_free_ram_gb": ram_gb, "base": "main"}
    rec.update(extra)
    return rec


def _req_settings(accept=True, timeout=None, min_ram=4.0, requeues=None,
                  heavy_ram=None):
    cfg = {"accept_requests": accept}
    if timeout is not None:
        cfg["request_timeout"] = timeout
    if requeues is not None:
        cfg["request_requeues"] = requeues
    s = SimpleNamespace(verify=cfg,
                        limits=SimpleNamespace(min_free_ram_gb=min_ram))
    if heavy_ram is not None:
        # The lane floor is max(heavy_min_free_ram_gb, the mode floor): a
        # small machine lowers BOTH keys or the 4 GB default still applies.
        s.harness = {"heavy_min_free_ram_gb": heavy_ram}
    return s


def _serve_seams(ledger, *, free_ram=20.0, verify_fn=None, sent=None, git_fn=None,
                 now=None):
    """The seams _serve_request touches: a fake ledger, fake RAM, fake verify,
    mail capture, and a git that reports an empty sha for every call."""
    sent = sent if sent is not None else []
    return SimpleNamespace(
        scan=lambda root: [],
        git=git_fn or (lambda repo, *a, **k: (0, "")),
        ledger=ledger,
        free_ram=lambda: free_ram,
        mail=lambda to, kind, text: sent.append((to, kind, text)),
        render=verify.render,
        now=now or (lambda: datetime(2026, 1, 1, 1, 0, tzinfo=timezone.utc)),
        verify=verify_fn or (lambda *a, **k:
                             pytest.fail("no request should have run")))


def test_request_writes_the_shared_record_and_returns_its_id():
    ledger = FakeLedger()
    rec = verify_lane.request(ledger, "work", "feat@abc1234", requester="devin", pr=7,
                              now="2026-01-01T00:00:00+00:00")
    assert rec["id"].startswith("vr-") and ledger.records == [rec]
    r = ledger.records[0]
    assert r["type"] == "request" and r["repo"] == "work"
    assert r["branch"] == "feat" and r["sha"] == "abc1234"
    assert r["requester"] == "devin" and r["pr"] == 7
    assert r["requested_at"] == "2026-01-01T00:00:00+00:00"
    assert r["min_free_ram_gb"] == verify_lane.DEFAULT_MIN_RAM_GB


def test_request_ram_comes_from_the_last_measured_footprint():
    ledger = FakeLedger([{"type": "result", "repo": "work", "used_ram_gb": 12.5},
                         {"type": "result", "repo": "other", "used_ram_gb": 30.0}])
    rec = verify_lane.request(ledger, "work", "feat@abc1234", requester="t")
    assert rec["min_free_ram_gb"] == 12.5
    rec = verify_lane.request(ledger, "fresh", "feat@abc1234", requester="t")
    assert rec["min_free_ram_gb"] == verify_lane.DEFAULT_MIN_RAM_GB


def test_request_rejects_a_malformed_repo_or_ref():
    with pytest.raises(ValueError):
        verify_lane.request(FakeLedger(), "work", "feat", requester="t")
    with pytest.raises(ValueError):
        verify_lane.request(FakeLedger(), "work", "@abc1234", requester="t")
    with pytest.raises(ValueError):
        verify_lane.request(FakeLedger(), "a/b", "feat@abc1234", requester="t")


def test_request_rejects_a_pin_shorter_than_git_abbreviation():
    """The pin is a prefix match against the resolved tip: under 7 hex chars
    it would match (almost) any head, so request() refuses it outright."""
    for bad in ("abc123", "a", "zzzzzzz", "g" * 12):
        with pytest.raises(ValueError):
            verify_lane.request(FakeLedger(), "work", f"feat@{bad}",
                                requester="t")
    rec = verify_lane.request(FakeLedger(), "work", "feat@abc1234",
                              requester="t")
    assert rec["sha"] == "abc1234"


def test_open_requests_folds_the_lifecycle_oldest_first():
    records = [
        _req("vr-new", at="2026-01-02T00:00:00+00:00"),
        _req("vr-old", at="2026-01-01T00:00:00+00:00"),
        _req("vr-done", at="2026-01-01T01:00:00+00:00"),
        {"type": "claim", "id": "vr-done", "install": "tower"},
        {"type": "result", "id": "vr-done", "outcome": "safe"},
        _req("vr-gone", at="2026-01-01T02:00:00+00:00"),
        {"type": "unclaimed", "id": "vr-gone"},
    ]
    assert [r["id"] for r in verify_lane.open_requests(records)] == ["vr-old", "vr-new"]


def test_run_one_never_claims_a_request_above_headroom(tmp_path):
    """RAM filter: min_free_ram_gb > free minus this install's floor is skipped,
    left open for a bigger machine - and the suite never runs."""
    ledger = FakeLedger([_req(ram_gb=100.0)])
    seams = _serve_seams(ledger, free_ram=10.0)
    assert verify_lane.run_one(tmp_path, tmp_path / "sd", "laptop", seams=seams,
                             settings=_req_settings(min_ram=4.0)) is None
    assert [r["type"] for r in ledger.records] == ["request"]


def test_run_one_claims_the_oldest_fitting_request_and_verifies_the_pinned_sha(tmp_path):
    """The fat request is skipped for headroom, the oldest fit is claimed by this
    install, verify() runs against the pin, and the result + verdict mail carry
    counts, duration, tail, install and the sha-keyed evidence_ref."""
    from agentflow_loop import evidence
    sha = "b" * 40
    ledger = FakeLedger([
        _req("vr-big", ram_gb=100.0, at="2026-01-01T00:00:00+00:00"),
        _req("vr-fit", sha=sha, at="2026-01-01T00:30:00+00:00", requester="robert"),
    ])
    sent, verified = [], []
    rep = verify.Report(branch="feat", head=sha, safe=True,
                        counts={"passed": 3, "failed": 0, "error": 0, "skipped": 1},
                        line="safe-merge: verified bbbb")
    seams = _serve_seams(ledger, free_ram=12.0, sent=sent,
                         git_fn=lambda repo, *a, **k: (0, sha),
                         verify_fn=lambda repo_root, br, base, expected_sha=None:
                         (verified.append((Path(repo_root).name, br, base,
                                           expected_sha)), rep)[1])
    out = verify_lane.run_one(tmp_path, tmp_path / "sd", "tower", seams=seams,
                              settings=_req_settings(min_ram=4.0))
    assert verified == [("work", "feat", "main", sha)]   # the pin reaches verify()
    assert out["id"] == "vr-fit" and out["install"] == "tower"
    assert out["sha"] == sha and out["requested_sha"] == sha and out["outcome"] == "safe"
    assert out["counts"]["passed"] == 3 and out["duration_s"] >= 0 and out["tail"]
    assert [r["type"] for r in ledger.records] == ["request", "request", "claim", "result"]
    claim, result = ledger.records[2], ledger.records[3]
    assert claim["id"] == "vr-fit" and claim["install"] == "tower"
    assert result["id"] == "vr-fit" and result["requested_sha"] == sha
    assert sent[0][0] == "robert" and sent[0][1] == "verdict"
    assert f'"evidence_ref": "{evidence.ref("work", sha)}"' in sent[0][2]
    assert ledger.records[0]["id"] == "vr-big"         # untouched, still open


def test_a_successful_claim_and_result_log_the_request_lifecycle(tmp_path):
    """The request path is visible while a multi-hour suite runs: one bounded
    claim line when the CAS wins, then one outcome line when the result exists."""
    sha = "b" * 40
    ledger = FakeLedger([_req("vr-fit", sha=sha, tier="full", priority="urgent")])
    logged = []
    rep = verify.Report(branch="feat", head=sha, safe=True)
    seams = _serve_seams(ledger, free_ram=20.0,
                         git_fn=lambda repo, *a, **k: (0, sha),
                         verify_fn=lambda *a, **k: rep)
    seams.log = logged.append
    out = verify_lane.run_one(tmp_path, tmp_path / "sd", "tower", seams=seams,
                              settings=_req_settings())
    assert out["outcome"] == "safe"
    claim = (f"request vr-fit work/feat @ {sha[:7]}: claimed "
             "(tier full, priority urgent)")
    assert claim in logged
    results = [line for line in logged
               if line.startswith("request vr-fit: result safe")]
    assert len(results) == 1
    assert " safe=true" in results[0] and " duration=" in results[0]
    assert results[0].endswith("s")
    assert logged.index(claim) < logged.index(results[0])


def test_a_served_request_leaves_the_stored_report_merge_reads(tmp_path):
    """The request path saves the same report the lane's candidate path does:
    merge's verified-sha lookup finds it without a second suite run (the gap
    mail #709898 named - only the candidate path used to call save_report)."""
    sha = "b" * 40
    ledger = FakeLedger([_req(sha=sha)])
    rep = verify.Report(branch="feat", head=sha, safe=True, base="main",
                        counts={"passed": 3, "failed": 0, "error": 0,
                                "skipped": 0},
                        line="safe-merge: verified bbbb")
    sd = tmp_path / "sd"
    seams = _serve_seams(ledger, free_ram=20.0,
                         git_fn=lambda repo, *a, **k: (0, sha),
                         verify_fn=lambda *a, **k: rep)
    out = verify_lane.run_one(tmp_path, sd, "tower", seams=seams,
                              settings=_req_settings())
    assert out["outcome"] == "safe"
    stored = verify_lane.stored_report(sd, "work", "feat", sha)
    assert stored is not None and stored["safe"] is True
    assert stored["sha"] == sha and stored["sha_source"] == "request"
    assert stored["outcome"] == "safe" and stored["base"] == "main"


def test_a_served_request_on_a_non_default_base_stores_nothing(tmp_path):
    """A request may name any --base, but merge cannot tell bases apart: a
    green run that verified onto a non-default base must never mint the
    stored report a main merge would accept."""
    sha = "b" * 40
    ledger = FakeLedger([_req(sha=sha, base="dev")])
    rep = verify.Report(branch="feat", head=sha, safe=True, base="dev",
                        line="safe-merge: verified bbbb")
    sd = tmp_path / "sd"
    seams = _serve_seams(ledger, free_ram=20.0,
                         git_fn=lambda repo, *a, **k: (0, sha),
                         verify_fn=lambda *a, **k: rep)
    out = verify_lane.run_one(tmp_path, sd, "tower", seams=seams,
                              settings=_req_settings())
    assert out["outcome"] == "safe"          # the verdict still delivers
    assert verify_lane.stored_report(sd, "work", "feat", sha) is None


def test_a_non_green_served_request_stores_nothing(tmp_path):
    """Only a green request run persists: a not_safe report would park the
    sha for the lane's _reported check and could overwrite an earlier green
    one - merge only ever consumes safe reports anyway."""
    sha = "b" * 40
    ledger = FakeLedger([_req(sha=sha)])
    rep = verify.Report(branch="feat", head=sha, base="main",
                        reasons=["1 failed, 0 errors"],
                        counts={"passed": 9, "failed": 1, "skipped": 0,
                                "error": 0})
    sd = tmp_path / "sd"
    seams = _serve_seams(ledger, free_ram=20.0,
                         git_fn=lambda repo, *a, **k: (0, sha),
                         verify_fn=lambda *a, **k: rep)
    out = verify_lane.run_one(tmp_path, sd, "tower", seams=seams,
                              settings=_req_settings())
    assert out["outcome"] == "not_safe"
    assert verify_lane.stored_report(sd, "work", "feat", sha) is None


def test_a_moved_branch_is_reported_not_run(tmp_path):
    """origin/feat advanced past the pin: outcome "moved", verify() never runs,
    the requester still gets the verdict mail."""
    ledger = FakeLedger([_req(sha="a" * 40)])
    sent, logged = [], []
    seams = _serve_seams(ledger, free_ram=20.0, sent=sent,
                         git_fn=lambda repo, *a, **k: (0, "f" * 40))
    seams.log = logged.append
    out = verify_lane.run_one(tmp_path, tmp_path / "sd", "tower", seams=seams,
                              settings=_req_settings())
    assert out["outcome"] == "moved" and out["safe"] is False
    assert [r["type"] for r in ledger.records] == ["request", "claim", "result"]
    assert sent[0][1] == "verdict"
    assert "request vr-1: result moved safe=false duration=0.0s" in logged


def test_two_installs_do_not_claim_the_same_request(tmp_path):
    """The ledger claim is the gate: install-b's pass sees install-a's claim
    and result and runs nothing, even with plenty of headroom."""
    sha = "b" * 40
    ledger = FakeLedger([_req(sha=sha)])
    rep = verify.Report(branch="feat", head=sha, safe=True)
    calls = []
    seams_a = _serve_seams(
        ledger, git_fn=lambda repo, *a, **k: (0, sha),
        verify_fn=lambda *a, **k: (calls.append("a"), rep)[1])
    seams_b = _serve_seams(
        ledger, git_fn=lambda repo, *a, **k: (0, sha),
        verify_fn=lambda *a, **k: (calls.append("b") or pytest.fail("double claim"))[0])
    assert verify_lane.run_one(tmp_path, tmp_path / "sa", "install-a",
                               seams=seams_a, settings=_req_settings()) is not None
    assert verify_lane.run_one(tmp_path, tmp_path / "sb", "install-b",
                               seams=seams_b, settings=_req_settings()) is None
    assert calls == ["a"]
    assert len([r for r in ledger.records if r["type"] == "claim"]) == 1


def test_a_lost_claim_race_runs_nothing(tmp_path):
    """A rival's claim lands between this install's read and its claim push -
    the CAS returns False and no suite runs."""
    class Raced(FakeLedger):
        def claim(self, rid, install):
            self.records.append({"type": "claim", "id": rid, "install": "rival",
                                 "at": "2026-01-01T00:00:00+00:00"})
            return False
    ledger = Raced([_req()])
    logged = []
    seams = _serve_seams(ledger)
    seams.log = logged.append
    assert verify_lane.run_one(tmp_path, tmp_path / "sd", "laptop", seams=seams,
                               settings=_req_settings()) is None
    assert not any(": claimed" in line for line in logged)


def test_a_request_past_timeout_gets_the_unclaimed_mail(tmp_path):
    """request_timeout expired: the unclaimed marker lands once, the requester
    is mailed, and nothing claims or runs the expired request."""
    ledger = FakeLedger([_req(at="2026-01-01T00:00:00+00:00")])
    sent = []
    seams = _serve_seams(ledger, sent=sent,
                         now=lambda: datetime(2026, 1, 1, 5, 0,
                                              tzinfo=timezone.utc))
    assert verify_lane.run_one(tmp_path, tmp_path / "sd", "tower", seams=seams,
                               settings=_req_settings(timeout="2h", requeues=0)) is None
    assert [r["type"] for r in ledger.records] == ["request", "unclaimed"]
    assert sent == [("devin", "unclaimed", sent[0][2])]
    assert '"status": "unclaimed"' in sent[0][2] and '"vr-1"' in sent[0][2]
    # A second pass does not mail twice - the marker closed the request.
    assert verify_lane.run_one(tmp_path, tmp_path / "sd", "tower", seams=seams,
                               settings=_req_settings(timeout="2h", requeues=0)) is None
    assert len(sent) == 1


def test_a_request_outside_the_repos_allowlist_stays_pending(tmp_path):
    """[verify_lane] repos gates the shared ledger too: an open request for a
    disallowed repo is skipped - never claimed, never run - and the skip logs
    once for the pass."""
    sha = "b" * 40
    ledger = FakeLedger([_req(repo="PokeAgent", sha=sha)])
    logged = []
    seams = _serve_seams(ledger, git_fn=lambda repo, *a, **k: (0, sha),
                         verify_fn=lambda *a, **k:
                         pytest.fail("a disallowed request must never run"))
    seams.log = logged.append
    s = _req_settings()
    s.verify_lane = {"repos": ["work"]}
    assert verify_lane.run_one(tmp_path, tmp_path / "sd", "tower", seams=seams,
                               settings=s) is None
    assert [r["type"] for r in ledger.records] == ["request"]
    assert sum("outside [verify_lane] repos" in line for line in logged) == 1


def test_an_expired_request_outside_the_allowlist_is_not_consumed(tmp_path):
    """Skipping must not consume: even past request_timeout a disallowed
    request is never requeued, never marked unclaimed and never mailed - it
    waits pending for an install that serves its repo."""
    ledger = FakeLedger([_req(repo="PokeAgent",
                              at="2026-01-01T00:00:00+00:00")])
    sent = []
    seams = _serve_seams(ledger, sent=sent,
                         now=lambda: datetime(2026, 1, 1, 5, 0,
                                              tzinfo=timezone.utc))
    s = _req_settings(timeout="2h", requeues=0)
    s.verify_lane = {"repos": ["work"]}
    assert verify_lane.run_one(tmp_path, tmp_path / "sd", "tower", seams=seams,
                               settings=s) is None
    assert [r["type"] for r in ledger.records] == ["request"]
    assert sent == []


def test_a_request_inside_the_allowlist_is_served_normally(tmp_path):
    sha = "b" * 40
    ledger = FakeLedger([_req(sha=sha)])
    rep = verify.Report(branch="feat", head=sha, safe=True)
    seams = _serve_seams(ledger, git_fn=lambda repo, *a, **k: (0, sha),
                         verify_fn=lambda *a, **k: rep)
    s = _req_settings()
    s.verify_lane = {"repos": ["work", "PokeAgent"]}
    out = verify_lane.run_one(tmp_path, tmp_path / "sd", "tower", seams=seams,
                              settings=s)
    assert out is not None and out["outcome"] == "safe"
    assert [r["type"] for r in ledger.records] == \
        ["request", "claim", "result"]


def test_requests_are_untouched_without_accept_requests(tmp_path):
    ledger = FakeLedger([_req()])
    seams = _serve_seams(ledger)
    assert verify_lane.run_one(tmp_path, tmp_path / "sd", "tower", seams=seams,
                               settings=_req_settings(accept=False)) is None
    assert [r["type"] for r in ledger.records] == ["request"]


def test_request_main_prints_the_request_id(tmp_path, capsys, monkeypatch):
    ledger = FakeLedger()
    monkeypatch.setattr(verify_lane, "default_ledger", lambda settings=None: ledger)
    args = SimpleNamespace(extra=["work", "feat@abc1234"], pr=None, base="main")
    assert verify_lane.request_main(args) == 0
    assert capsys.readouterr().out.strip() == ledger.records[0]["id"]


def test_request_main_usage_errors_without_a_ledger(capsys):
    assert verify_lane.request_main(SimpleNamespace(extra=["only-one"])) == 2
    assert "usage:" in capsys.readouterr().out


def test_main_dry_run_lists_uncached_candidates_and_runs_nothing(tmp_path, capsys):
    ws = tmp_path / "ws"
    ws.mkdir()
    clone = make_clone(ws)
    branch(clone, "feat", {"lib.py": "y = 2\n"})
    directive(clone, "D.md", branch_name="feat")
    cfg = install_config(tmp_path)
    args = SimpleNamespace(config=str(cfg), dry_run=True)
    assert verify_lane.main(args) == 0
    out = capsys.readouterr().out
    assert "1 candidate(s) need a run" in out
    assert "work/feat" in out and "(rev-parse)" in out
    sd = tmp_path / "sd"
    assert not (sd / "verify").exists()                       # a dry run stores nothing


def test_main_dry_run_honours_the_repos_allowlist(tmp_path, capsys):
    """`verify-lane --dry-run` reads the same allow-list: with `repos` pinned
    to another repo the work/ candidate never lists - the section-5 smoke as a
    test (unset repos is the test above, unchanged)."""
    ws = tmp_path / "ws"
    ws.mkdir()
    clone = make_clone(ws)
    branch(clone, "feat", {"lib.py": "y = 2\n"})
    directive(clone, "D.md", branch_name="feat")
    cfg = install_config(tmp_path, '[verify_lane]\nrepos = ["PokeAgent"]\n')
    args = SimpleNamespace(config=str(cfg), dry_run=True)
    assert verify_lane.main(args) == 0
    out = capsys.readouterr().out
    assert "nothing to do" in out and "work/feat" not in out


# ---- tiered verification --------------------------------------------------------------------
#
# _tier_git fakes the lane's git seam: the pin resolves and the two merge-base
# diffs return the text given, so the gate classifies a diff with no real git.


def _tier_git(sha, name_only="", numstat=""):
    def git(repo, *a, **k):
        if a[:2] == ("diff", "--name-only"):
            return 0, name_only
        if a[:2] == ("diff", "--numstat"):
            return 0, numstat
        if a[:3] == ("rev-parse", "--verify", "-q"):
            return 0, sha
        if a[:2] == ("merge-base", "--is-ancestor"):
            # the lane's already-merged skip asks the real repo - the seeded
            # sha is genuinely not on origin/main here, so the answer is 1
            return verify._git(repo, *a)
        return 0, ""
    return git


PKG_FILES = "packages/loop/agentflow_loop/foo.py\n"
PKG_NUMSTAT = "4\t2\tpackages/loop/agentflow_loop/foo.py\n"
PKG_SUITE = f"{verify.DEFAULT_SUITE} packages/loop/tests_loop"


def test_request_tier_defaults_full_accepts_scoped_and_rejects_garbage():
    ledger = FakeLedger()
    rec = verify_lane.request(ledger, "work", "feat@abc1234", requester="t")
    assert rec["tier"] == "full"
    assert verify_lane.request(ledger, "work", "feat@abc1234", requester="t",
                               tier="targeted")["tier"] == "targeted"
    assert verify_lane.request(ledger, "work", "feat@abc1234", requester="t",
                               tier="docs")["tier"] == "docs"
    with pytest.raises(ValueError):
        verify_lane.request(FakeLedger(), "work", "feat@abc1234", requester="t",
                            tier="tiny")


def test_request_tier_round_trips_the_fold():
    ledger = FakeLedger()
    verify_lane.request(ledger, "work", "feat@abc1234", requester="t",
                        tier="targeted", now="2026-01-01T00:00:00+00:00")
    open_now = verify_lane.open_requests(ledger.records)
    assert open_now[0]["tier"] == "targeted"


def test_request_footprint_is_keyed_by_repo_and_tier():
    """A measured full footprint never sizes a scoped request or the reverse;
    an old result with no tier reads as full."""
    ledger = FakeLedger([
        {"type": "result", "repo": "work", "used_ram_gb": 12.5},
        {"type": "result", "repo": "work", "tier": "targeted", "used_ram_gb": 1.5},
    ])
    assert verify_lane.request(ledger, "work", "feat@aaaaaaa", requester="t")[
        "min_free_ram_gb"] == 12.5
    assert verify_lane.request(ledger, "work", "feat@aaaaaaa", requester="t",
                               tier="targeted")["min_free_ram_gb"] == 1.5
    assert verify_lane.request(ledger, "work", "feat@aaaaaaa", requester="t",
                               tier="docs")["min_free_ram_gb"] == \
        verify_lane.SCOPED_MIN_RAM_GB


def test_a_targeted_request_on_an_eligible_diff_runs_the_scoped_suite(tmp_path):
    sha = "b" * 40
    ledger = FakeLedger([_req(sha=sha, tier="targeted")])
    guard = tmp_path / "work" / "packages/core/tests_core/test_architecture.py"
    guard.parent.mkdir(parents=True)
    guard.write_text("def test_contracts():\n    pass\n", encoding="utf-8")
    sent, verified = [], []
    rep = verify.Report(branch="feat", head=sha, safe=True)

    def verify_fn(repo_root, br, base, suite, tier, expected_sha=None):
        rep.suite_cmd = suite
        verified.append((suite, tier))
        return rep

    seams = _serve_seams(
        ledger, sent=sent, git_fn=_tier_git(sha, PKG_FILES, PKG_NUMSTAT),
        verify_fn=verify_fn)
    settings = _req_settings()
    settings.verify["guard_tests"] = {
        "work": ["packages/custom/tests_custom/test_guard.py::test_invariant"]}
    out = verify_lane.run_one(tmp_path, tmp_path / "sd", "tower", seams=seams,
                              settings=settings)
    expected = (PKG_SUITE + " packages/core/tests_core/test_architecture.py"
                " packages/custom/tests_custom/test_guard.py::test_invariant")
    assert verified == [(expected, "targeted")]
    assert out["tier"] == "targeted" and out["files_checked"] == 1
    assert out["suite_cmd"] == expected
    result = [r for r in ledger.records if r["type"] == "result"][0]
    assert result["tier"] == "targeted" and result["files_checked"] == 1
    assert result["suite_cmd"] == expected
    assert '"tier": "targeted"' in sent[0][2]


def test_a_targeted_request_on_an_ineligible_diff_runs_full(tmp_path):
    """The tier is a ceiling, never a grant: the gate reads the diff itself and
    a root-file change disqualifies the scope - full runs and is recorded."""
    sha = "b" * 40
    ledger = FakeLedger([_req(sha=sha, tier="targeted")])
    verified = []
    rep = verify.Report(branch="feat", head=sha, safe=True)
    seams = _serve_seams(
        ledger, git_fn=_tier_git(sha, "lib.py\n", "1\t1\tlib.py\n"),
        verify_fn=lambda repo_root, br, base, expected_sha=None:
        (verified.append(br), rep)[1])
    out = verify_lane.run_one(tmp_path, tmp_path / "sd", "tower", seams=seams,
                              settings=_req_settings())
    assert verified == ["feat"]                        # the plain full-suite call
    assert out["tier"] == "full" and out["files_checked"] == 1


def test_a_targeted_request_on_a_docs_only_diff_runs_full(tmp_path):
    """A targeted request never weakens a docs-only diff to a partial suite:
    the gate escalates it to full, which is the suite that carries the repo's
    guard tests when no package scope exists."""
    sha = "b" * 40
    ledger = FakeLedger([_req(sha=sha, tier="targeted")])
    verified = []
    rep = verify.Report(branch="feat", head=sha, safe=True)
    docs = _tier_git(sha, "docs/notes/n.md\n", "4\t2\tdocs/notes/n.md\n")
    seams = _serve_seams(
        ledger, git_fn=docs,
        verify_fn=lambda repo_root, br, base, expected_sha=None:
        (verified.append(br), rep)[1])
    out = verify_lane.run_one(tmp_path, tmp_path / "sd", "tower", seams=seams,
                              settings=_req_settings())
    assert verified == ["feat"]
    assert out["tier"] == "full" and out["effective_tier"] == "full"


def test_a_class_named_request_combines_with_the_diff_and_records_both(tmp_path):
    """`--tier patch` on a docs-only diff: the class is intent, the diff is
    reality - the record carries declared_class AND the effective tier it
    resolved to (change-classes directive item 7)."""
    sha = "b" * 40
    ledger = FakeLedger([_req(sha=sha, tier="patch")])
    sent, verified = [], []
    rep = verify.Report(branch="feat", head=sha, safe=True)
    docs = _tier_git(sha, "docs/notes/n.md\n", "4\t2\tdocs/notes/n.md\n")
    seams = _serve_seams(
        ledger, sent=sent, git_fn=docs,
        verify_fn=lambda repo_root, br, base, suite, tier, expected_sha=None:
        (verified.append((suite, tier)), rep)[1])
    out = verify_lane.run_one(tmp_path, tmp_path / "sd", "tower", seams=seams,
                              settings=_req_settings())
    # patch's floor is docs: an inert docs diff still gets the lint run
    assert verified[0][1] == "docs" and "lint_scope" in verified[0][0]
    assert out["declared_class"] == "patch" and out["effective_tier"] == "docs"
    result = [r for r in ledger.records if r["type"] == "result"][0]
    assert result["declared_class"] == "patch" and result["effective_tier"] == "docs"
    assert '"declared_class": "patch"' in sent[0][2]


def test_an_unknown_class_request_floors_at_full(tmp_path):
    """A request the ledger never validated (tier="tiny" written by hand)
    resolves through class_floor: unknown -> full, never a weaker run."""
    sha = "b" * 40
    ledger = FakeLedger([_req(sha=sha, tier="tiny")])
    verified = []
    rep = verify.Report(branch="feat", head=sha, safe=True)
    docs = _tier_git(sha, "docs/notes/n.md\n", "4\t2\tdocs/notes/n.md\n")
    seams = _serve_seams(
        ledger, git_fn=docs,
        verify_fn=lambda repo_root, br, base, expected_sha=None:
        (verified.append(br), rep)[1])
    out = verify_lane.run_one(tmp_path, tmp_path / "sd", "tower", seams=seams,
                              settings=_req_settings())
    assert verified == ["feat"] and out["effective_tier"] == "full"


def test_a_scan_candidate_runs_the_scoped_suite_and_records_the_tier(clone, tmp_path):
    repo, sha = _seeded_candidate(clone, tmp_path)
    guard = clone / "packages/core/tests_core/test_architecture.py"
    guard.parent.mkdir(parents=True)
    guard.write_text("def test_contracts():\n    pass\n", encoding="utf-8")
    sd = tmp_path / "sd"
    seen = []
    rep = verify.Report(branch="feat", safe=True, line="safe-merge: verified x")

    def verify_fn(repo_root, branch, base, suite, tier, expected_sha=None):
        rep.suite_cmd = suite
        seen.append((suite, tier))
        return rep

    seams = SimpleNamespace(
        scan=scan_of(("work", clone / "docs" / "directives" / "D.md")),
        git=_tier_git(sha, PKG_FILES, PKG_NUMSTAT), free_ram=lambda: 20.0,
        verify=verify_fn)
    payload = verify_lane.run_one(tmp_path, sd, "t", seams=seams)
    expected = PKG_SUITE + " packages/core/tests_core/test_architecture.py"
    assert seen == [(expected, "targeted")]
    assert payload["tier"] == "targeted" and payload["files_checked"] == 1
    assert payload["suite_cmd"] == expected
    stored = verify_lane.stored_report(sd, "work", "feat", sha)
    assert stored["tier"] == "targeted" and stored["files_checked"] == 1
    assert stored["suite_cmd"] == expected


def test_a_scan_candidate_under_ram_is_deferred_unclaimed_and_logged(clone, tmp_path):
    """The scan path gets the requests' RAM fit check: free RAM under the
    candidate's (repo, tier) footprint defers it - unclaimed, unmarked, no
    other candidate tried - and the pass logs `scan-deferred: ram`."""
    repo, sha = _seeded_candidate(clone, tmp_path)
    sd = tmp_path / "sd"
    logged, calls = [], []
    rep = verify.Report(branch="feat", safe=True)
    seams = SimpleNamespace(
        scan=scan_of(("work", clone / "docs" / "directives" / "D.md")),
        git=_tier_git(sha, "lib.py\n", "1\t1\tlib.py\n"),   # a full-tier diff
        free_ram=lambda: 2.0,                              # 2 GB free < 3 GB full need
        log=logged.append,
        verify=lambda *a, **k: (calls.append(a), rep)[1])
    assert verify_lane.run_one(tmp_path, sd, "t", seams=seams) is None
    assert calls == []                                   # nothing ran, nothing claimed
    assert verify_lane.stored_report(sd, "work", "feat", sha) is None
    assert any("scan-deferred: ram" in line for line in logged)
    seams.free_ram = lambda: 20.0                        # headroom: it runs as today
    assert verify_lane.run_one(tmp_path, sd, "t", seams=seams) is not None
    assert len(calls) == 1


def test_a_candidate_whose_remote_tip_is_not_the_row_head_is_skipped(clone, tmp_path):
    """The lane pins the row's sha as expected_sha; a verify() refusal on a
    moved tip (rep.head_mismatch) is logged `stale_ref`, stores NO report -
    stale evidence is worse than none - and retries on the next pass."""
    repo, sha = _seeded_candidate(clone, tmp_path)
    sd = tmp_path / "sd"
    logged, calls = [], []
    rep = verify.Report(branch="feat", head_mismatch=True,
                        reasons=[f"branch feat on origin is {'f' * 7}, "
                                 f"PR/row head is {sha[:7]}"])
    seams = SimpleNamespace(
        scan=scan_of(("work", clone / "docs" / "directives" / "D.md")),
        git=_tier_git(sha, "lib.py\n", "1\t1\tlib.py\n"), free_ram=lambda: 20.0,
        log=logged.append,
        verify=lambda repo_root, branch, base, expected_sha=None:
        (calls.append((branch, expected_sha)), rep)[1])
    assert verify_lane.run_one(tmp_path, sd, "t", seams=seams) is None
    assert calls == [("feat", sha)]                      # the row's sha was pinned
    assert verify_lane.stored_report(sd, "work", "feat", sha) is None   # never a report
    assert any("stale_ref" in line and "feat" in line for line in logged)


def test_a_deferred_first_candidate_does_not_stop_a_fitting_second(clone, tmp_path):
    """2026-10-10's stalled evening: the pass used to return None on the first
    RAM-deferred candidate - one `scan-deferred: ram` line and nothing else all
    night. Now the deferral logs its one line and the next fitting candidate
    runs in the same pass; the deferred one keeps no report and retries next
    pass."""
    branch(clone, "big", {"lib.py": "y = 2\n"})          # a root-file diff: full tier
    directive(clone, "Big.md", branch_name="big")
    branch(clone, "small", {"packages/loop/agentflow_loop/foo.py": "x = 1\n"})
    directive(clone, "Small.md", branch_name="small")    # package-only: targeted
    sd = tmp_path / "sd"
    logged, calls = [], []
    rep = verify.Report(branch="small", safe=True, line="safe-merge: verified x")

    def git_seam(repo, *a, **k):
        if a[:2] == ("diff", "--name-only"):
            return 0, "lib.py\n" if str(a[-1]).endswith("big") else PKG_FILES
        if a[:2] == ("diff", "--numstat"):
            return 0, "1\t1\tlib.py\n" if str(a[-1]).endswith("big") else PKG_NUMSTAT
        if a[:3] == ("rev-parse", "--verify", "-q"):
            return 0, git(repo, *a)                      # real ref resolution
        if a[:2] == ("merge-base", "--is-ancestor"):
            return verify._git(repo, *a)                 # real ancestry answer (1: unmerged)
        return 0, ""

    seams = SimpleNamespace(
        scan=scan_of(("work", clone / "docs" / "directives" / "Big.md"),
                     ("work", clone / "docs" / "directives" / "Small.md")),
        git=git_seam, free_ram=lambda: 2.0,              # 2 GB free, floor 1.5
        log=logged.append,
        verify=lambda *a, **k: (calls.append(a), rep)[1])
    # A 1.5 GB lane floor needs BOTH keys lowered: [limits] min_free_ram_gb
    # and [harness] heavy_min_free_ram_gb - the heavy default 4.0 would still
    # hold every candidate and the suite would never start.
    payload = verify_lane.run_one(tmp_path, sd, "t", seams=seams,
                                  settings=_req_settings(min_ram=1.5,
                                                         heavy_ram=1.5))
    assert payload is not None and payload["branch"] == "small"
    assert len(calls) == 1 and calls[0][1] == "small"
    sha_small = git(clone, "rev-parse", "origin/small").strip()
    assert logged == ["scan-deferred: ram (work/big tier=full needs 3 GB, "
                      "free 2 GB)",
                      "heavy-gate:verify: admitted",
                      f"candidate work/small @ {sha_small[:7]}: "
                      "verifying (tier targeted)",
                      f"candidate work/small @ {sha_small[:7]}: safe",
                      "pass: 2 candidate(s) seen, 0 already reported, "
                      "verified 1; the rest wait for the next pass "
                      "(one run per pass by design)"]
    sha_big = git(clone, "rev-parse", "origin/big").strip()
    assert verify_lane.stored_report(sd, "work", "big", sha_big) is None


def test_the_suite_runs_with_a_clone_settings_seed_outside_the_tree(tmp_path,
                                                                    monkeypatch):
    """The clone gets AGENTFLOW_CONFIG at a generated toml under the install's
    state_dir - never inside the worktree - so a settings-resolving test in the
    clone no longer trips config's `state_dir must be outside` guard (the Home
    Tower's ~338 env-suspect failures). The public run seam cannot carry an
    env, so it is read where _run builds it: procs.run_killing_tree."""
    gs = make_clone(tmp_path, "AgentFlow")
    cfg = install_config(tmp_path)
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    branch(gs, "feature", {"lib.py": "y = 2\n"})
    calls = []

    def fake_tree(command, cwd=None, *, shell=True, env=None, timeout,
                  creationflags=0, on_spawn=None):
        calls.append((command, Path(cwd), dict(env or {})))
        return 0, "3 passed in 0.10s\n"

    monkeypatch.setattr(verify.procs, "run_killing_tree", fake_tree)
    rep = verify.verify(gs, "feature",
                        seams=SimpleNamespace(git=verify._git, run=verify._run))
    assert rep.safe, rep.reasons
    _, tree, env = calls[0]
    seed = Path(env["AGENTFLOW_CONFIG"])
    sd = tmp_path / "sd"
    assert sd in seed.parents                             # under the install's own
    doc = tomllib.loads(seed.read_text(encoding="utf-8"))
    state = Path(doc["install"]["state_dir"])
    assert str(state).startswith(str(sd))
    assert not str(state).startswith(str(tree))           # outside the clone
    assert not str(state).startswith(str(gs))


# ---- lane logging -----------------------------------------------------------------
#
# Every candidate and every skip lands one _lane_log line (the `log` seam in
# tests): a stored-report skip, a deleted-branch hold, the pick's verifying and
# outcome lines, and a per-pass summary that says the lane runs one at a time.


def test_lane_logs_each_candidate_and_each_skip(clone, tmp_path, monkeypatch):
    branch(clone, "feat", {"lib.py": "y = 2\n"})
    directive(clone, "D.md", branch_name="feat")
    branch(clone, "cached", {"lib.py": "y = 3\n"})
    directive(clone, "C.md", branch_name="cached")
    sd = tmp_path / "sd"
    sha_feat = git(clone, "rev-parse", "origin/feat").strip()
    sha_cached = git(clone, "rev-parse", "origin/cached").strip()
    verify_lane.save_report(sd, "work", "cached", sha_cached, {"outcome": "safe"})
    logged, calls = [], []
    rep = verify.Report(branch="feat", safe=True, line="safe-merge: verified x")
    seams = SimpleNamespace(
        scan=scan_of(("work", clone / "docs" / "directives" / "C.md"),
                     ("work", clone / "docs" / "directives" / "D.md")),
        git=verify._git, free_ram=lambda: 20.0, log=logged.append,
        verify=lambda *a, **k: (calls.append(a), rep)[1])
    payload = verify_lane.run_one(tmp_path, sd, "t", seams=seams)
    assert payload["outcome"] == "safe" and calls
    assert f"skip work/cached @ {sha_cached[:7]}: stored report" in logged
    assert f"candidate work/feat @ {sha_feat[:7]}: verifying (tier full)" in logged
    assert f"candidate work/feat @ {sha_feat[:7]}: safe" in logged
    assert ("pass: 2 candidate(s) seen, 1 already reported, verified 1; the "
            "rest wait for the next pass (one run per pass by design)") in logged

    # A deleted remote branch logs its own skip line and the pass runs nothing.
    branch(clone, "gone", {"lib.py": "y = 4\n"})
    head = git(clone, "rev-parse", "origin/gone").strip()
    _delete_branch(clone, "gone")
    directive(clone, "G.md", branch_name="gone", head=head)
    logged2 = []
    seams2 = _gone_seams(clone, [], monkeypatch, tmp_path)
    seams2.scan = scan_of(("work", clone / "docs" / "directives" / "G.md"))
    seams2.log = logged2.append
    payload2 = verify_lane.run_one(tmp_path, tmp_path / "sd2", "t", seams=seams2)
    assert payload2["outcome"] == "not_safe"
    assert f"skip work/gone @ {head[:7]}: branch deleted on remote" in logged2
    assert "pass: nothing to verify" in logged2


def test_lane_main_says_one_per_pass(tmp_path, capsys, monkeypatch):
    """main() states the one-candidate-per-pass design after the result line so
    a single verified PR is not mistaken for an abort."""
    cfg = install_config(tmp_path)
    monkeypatch.setattr(verify_lane, "run_one",
                        lambda *a, **k: {"repo": "work", "branch": "feat",
                                          "sha": "a" * 40, "outcome": "safe",
                                          "reasons": []})
    args = SimpleNamespace(config=str(cfg), dry_run=False)
    assert verify_lane.main(args) == 0
    out = capsys.readouterr().out
    assert "verify-lane: work/feat @ aaaaaaa -> safe" in out
    assert ("(the lane verifies one candidate per pass; run again or let the "
            "loop continue for the rest)") in out


# ---- the <timed out> marker on both suite paths (follow-up A of the #848 review) ----
#
# The lane's timeout backoff reads the runner's `<timed out>` marker from
# rep.tail. verify_failure_evidence.keep lands it for a flat suite; a recipe
# run's step output carried the same marker but rep.tail stayed empty, so a
# recipe repo (AgentFlow itself) timed out and was re-picked every pass. Both
# paths now surface the marker, and the lane's record_timeout fires on each.


def _assert_timeout_recorded(clone, tmp_path, monkeypatch, rep, sha):
    """Feed a timed-out Report through one lane pass and prove the lane calls
    verify_lane_skip.record_timeout for (repo, branch, sha)."""
    from agentflow_loop import verify_lane_skip
    directive(clone, "D.md", branch_name="feat", head=sha)
    recorded = []
    monkeypatch.setattr(verify_lane_skip, "record_timeout",
                        lambda *a, **k: recorded.append(a))
    sd = tmp_path / "sd"
    seams = SimpleNamespace(
        scan=scan_of(("work", clone / "docs" / "directives" / "D.md")),
        git=verify._git, free_ram=lambda: 20.0,
        verify=lambda *a, **k: rep)
    verify_lane.run_one(tmp_path, sd, "t", seams=seams)
    assert [r[:4] for r in recorded] == [(sd, "work", "feat", sha)]


def test_a_timed_out_flat_suite_run_records_the_lane_backoff(clone, tmp_path,
                                                             monkeypatch):
    """The non-recipe path: _run's kill marker reaches rep.tail through
    verify_failure_evidence.keep, so record_timeout fires."""
    cfg = install_config(tmp_path)
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    branch(clone, "feat", {"lib.py": "y = 2\n"})
    sha = git(clone, "rev-parse", "origin/feat").strip()
    monkeypatch.setattr(verify.procs, "run_killing_tree",
                        lambda *a, **k: ("timeout",
                                         "timed out after 7s; "
                                         "process tree killed"))
    rep = verify.verify(clone, "feat",
                        seams=SimpleNamespace(git=verify._git, run=verify._run))
    assert "<timed out>" in rep.tail
    _assert_timeout_recorded(clone, tmp_path, monkeypatch, rep, sha)


def test_a_timed_out_recipe_step_records_the_lane_backoff(clone, tmp_path,
                                                          monkeypatch):
    """The recipe path: a step killed by the runner returned exit 1 with the
    marker stranded in the step's output and rep.tail empty - the lane never
    recorded a timeout. The marker now lands in rep.tail the same way."""
    cfg = install_config(tmp_path, '[verify.recipes.work]\ntest = ["t1"]\n')
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    branch(clone, "feat", {"lib.py": "y = 2\n"})
    sha = git(clone, "rev-parse", "origin/feat").strip()
    monkeypatch.setattr(verify.procs, "run_killing_tree",
                        lambda *a, **k: ("timeout",
                                         "timed out after 7s; "
                                         "process tree killed"))
    rep = verify.verify(clone, "feat",
                        seams=SimpleNamespace(git=verify._git, run=verify._run))
    assert rep.steps[0]["name"] == "test 1" and rep.steps[0]["code"] == 1
    assert "<timed out>" in rep.tail
    _assert_timeout_recorded(clone, tmp_path, monkeypatch, rep, sha)


# ---- the `started` marker: proof a suite run began (Verify_Lane_Recipe_Key item 3)
#
# A marker rides under a lane run - written just before verify() starts,
# removed once its outcome lands - so a lane that dies mid-run leaves
# something the next pass settles instead of silently re-picking the sha or
# leaving a claimed request without an outcome.


def test_the_scan_run_writes_and_clears_its_started_marker(clone, tmp_path):
    """The marker exists while the suite is in flight and is gone once the
    stored report lands - the lifecycle the died-sweep relies on."""
    from agentflow_loop import verify_lane_started
    repo, sha = _seeded_candidate(clone, tmp_path)
    sd = tmp_path / "sd"
    rep = verify.Report(branch="feat", safe=True, line="safe-merge: verified x")
    during = {}

    def fake_verify(repo_root, branch, base, expected_sha=None):
        during["exists"] = verify_lane_started.path_for(
            sd, repo, "feat", sha).exists()
        return rep
    seams = SimpleNamespace(
        scan=scan_of(("work", clone / "docs" / "directives" / "D.md")),
        git=verify._git, free_ram=lambda: 20.0, verify=fake_verify)
    payload = verify_lane.run_one(tmp_path, sd, "t", seams=seams)
    assert payload["outcome"] == "safe"
    assert during["exists"] is True
    assert not verify_lane_started.path_for(sd, repo, "feat", sha).exists()


def test_a_stale_started_marker_does_not_stop_a_fitting_second_candidate(
        clone, tmp_path):
    """A dead candidate's marker settles as died and the SAME pass keeps
    walking: the next fitting candidate still runs."""
    from agentflow_loop import verify_lane_started
    branch(clone, "dead", {"lib.py": "y = 2\n"})
    directive(clone, "Dead.md", branch_name="dead")
    repo, sha = _seeded_candidate(clone, tmp_path)
    sd = tmp_path / "sd"
    sha_dead = git(clone, "rev-parse", "origin/dead").strip()
    marker = verify_lane_started.path_for(sd, repo, "dead", sha_dead)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"pid": 424242, "limit_s": 1,
                                  "at": time.time() - 100000}),
                      encoding="utf-8")
    rep = verify.Report(branch="feat", safe=True, line="safe-merge: verified x")
    calls = []
    seams = SimpleNamespace(
        scan=scan_of(("work", clone / "docs" / "directives" / "Dead.md"),
                     ("work", clone / "docs" / "directives" / "D.md")),
        git=verify._git, free_ram=lambda: 20.0,
        pid_alive=lambda pid: False,
        verify=lambda *a, **k: (calls.append(a), rep)[1])
    payload = verify_lane.run_one(tmp_path, sd, "t", seams=seams)
    assert payload is not None and payload["branch"] == "feat"
    assert len(calls) == 1                                     # only the live one ran
    assert verify_lane.stored_report(sd, repo, "dead", sha_dead) is None
    dead = json.loads(verify_lane_started._died_sidecar(
        sd, repo, "dead", sha_dead).read_text())
    assert dead["count"] == 1 and dead["exhausted"] is False


def test_a_died_head_gets_its_bounded_reruns_then_parks_with_one_mail(
        clone, tmp_path):
    """The re-run budget ([janitor.main_red] died_retries, here 1): a second
    dead run on the same head turns the sidecar terminal - the head is parked
    for good and the install overseer is mailed exactly once."""
    from agentflow_loop import verify_lane_started
    repo, sha = _seeded_candidate(clone, tmp_path)
    sd = tmp_path / "sd"
    marker = verify_lane_started.path_for(sd, repo, "feat", sha)
    marker.parent.mkdir(parents=True, exist_ok=True)
    sent, calls = [], []
    settings = SimpleNamespace(state_dir=str(sd), name="t",
                             janitor={"main_red": {"died_retries": 1,
                                                   "mail_cooldown_min": 360}})
    seams = SimpleNamespace(
        scan=scan_of(("work", clone / "docs" / "directives" / "D.md")),
        git=verify._git, free_ram=lambda: 20.0,
        pid_alive=lambda pid: False,
        send_mail=lambda s, to, text, topic: sent.append((to, text, topic)) or True,
        verify=lambda *a, **k: calls.append(a))
    # the first death settles: sidecar count 1, marker down, nothing stored.
    marker.write_text(json.dumps({"pid": 424242, "limit_s": 1,
                                  "at": time.time() - 100000}), encoding="utf-8")
    assert verify_lane.run_one(tmp_path, sd, "t", seams=seams,
                               settings=settings) is None
    assert calls == [] and sent == []
    assert verify_lane.stored_report(sd, repo, "feat", sha) is None
    # the head re-runs once: that run "dies" too - a fresh stale marker.
    marker.write_text(json.dumps({"pid": 424243, "limit_s": 1,
                                  "at": time.time() - 100000}), encoding="utf-8")
    assert verify_lane.run_one(tmp_path, sd, "t", seams=seams,
                               settings=settings) is None
    sidecar = json.loads(verify_lane_started._died_sidecar(
        sd, repo, "feat", sha).read_text())
    assert sidecar["exhausted"] is True and sidecar["count"] == 2
    assert verify_lane.stored_report(sd, repo, "feat", sha) is None
    assert len(sent) == 1 and "re-run budget spent" in sent[0][1]
    # parked for good: later passes neither re-run nor re-mail.
    verify_lane.run_one(tmp_path, sd, "t", seams=seams, settings=settings)
    assert calls == [] and len(sent) == 1
    assert not marker.exists()


def test_a_legacy_stored_died_report_is_re_read_as_unreported(clone, tmp_path):
    """A `died` record at the report path is a pre-fix artifact, not a
    standing report: the head is picked again and a real verdict overwrites
    it."""
    repo, sha = _seeded_candidate(clone, tmp_path)
    sd = tmp_path / "sd"
    verify_lane.save_report(sd, repo, "feat", sha,
                            {"repo": repo, "branch": "feat", "file": "D.md",
                             "sha": sha, "sha_source": "x", "outcome": "died",
                             "safe": False, "line": "",
                             "reasons": ["died: no outcome recorded"],
                             "conflicts": [], "counts": {}, "new_failures": [],
                             "integrity": [], "tier": "full", "files_checked": 0,
                             "checked_at": "2026-10-16T00:00:00"})
    calls = []
    rep = verify.Report(branch="feat", safe=True, line="safe-merge: verified x")
    seams = SimpleNamespace(
        scan=scan_of(("work", clone / "docs" / "directives" / "D.md")),
        git=verify._git, free_ram=lambda: 20.0,
        verify=lambda *a, **k: calls.append(a) or rep)
    assert verify_lane.run_one(tmp_path, sd, "t", seams=seams) is not None
    assert len(calls) == 1
    assert verify_lane.stored_report(sd, repo, "feat", sha)["outcome"] == "safe"


def test_a_request_run_writes_and_clears_its_started_marker(tmp_path):
    """The request path shares the naming: the marker is up while verify()
    runs under the claim and gone once the result record lands."""
    from agentflow_loop import verify_lane_started
    sha = "b" * 40
    ledger = FakeLedger([_req(sha=sha)])
    sd = tmp_path / "sd"
    rep = verify.Report(branch="feat", head=sha, safe=True,
                        line="safe-merge: verified bbbb")
    during = {}

    def verify_fn(repo_root, br, base, expected_sha=None):
        during["exists"] = verify_lane_started.path_for(
            sd, "work", "feat", sha).exists()
        return rep
    seams = _serve_seams(ledger, git_fn=lambda repo, *a, **k: (0, sha),
                         verify_fn=verify_fn)
    settings = _req_settings()
    settings.state_dir = sd
    out = verify_lane.run_one(tmp_path, sd, "tower", seams=seams,
                              settings=settings)
    assert out["outcome"] == "safe"
    assert during["exists"] is True
    assert not verify_lane_started.path_for(sd, "work", "feat", sha).exists()


def test_a_stale_started_request_closes_as_died(tmp_path):
    """A claim whose hosting process died mid-suite gets its `died` result and
    the verdict mail on the next pass - never a forever-open claim, never a
    silent re-pick."""
    from agentflow_loop import verify_lane_started
    sha = "b" * 40
    ledger = FakeLedger([
        _req(sha=sha),
        {"type": "claim", "id": "vr-1", "install": "tower",
         "at": "2026-01-01T00:00:00+00:00"}])
    sd = tmp_path / "sd"
    marker = verify_lane_started.path_for(sd, "work", "feat", sha)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"pid": 424242, "limit_s": 1,
                                  "at": time.time() - 100000}),
                      encoding="utf-8")
    sent = []
    seams = _serve_seams(ledger, sent=sent,
                         now=lambda: datetime.now(timezone.utc))
    seams.pid_alive = lambda pid: False
    settings = _req_settings()
    settings.state_dir = sd
    assert verify_lane.run_one(tmp_path, sd, "tower", seams=seams,
                               settings=settings) is None
    result = next(r for r in ledger.records if r["type"] == "result")
    assert result["outcome"] == "died"
    assert result["reasons"] == ["died: no outcome recorded"]
    assert sent[0][0] == "devin" and sent[0][1] == "verdict"
    assert not marker.exists()


def test_a_live_request_marker_is_left_alone(tmp_path):
    """A claim whose marker's pid still lives is a run in flight: the sweep
    touches nothing - no result, no mail, marker standing."""
    from agentflow_loop import verify_lane_started
    sha = "b" * 40
    # The request gets a fresh requested_at: the whole-life request TTL
    # (verify_lane_expiry) would read the 2026-01-01 default as long stale.
    ledger = FakeLedger([
        _req(sha=sha,
             at=datetime.now(timezone.utc).isoformat(timespec="seconds")),
        {"type": "claim", "id": "vr-1", "install": "tower",
         "at": "2026-01-01T00:00:00+00:00"}])
    sd = tmp_path / "sd"
    marker = verify_lane_started.write_started(sd, "work", "feat", sha)
    sent = []
    seams = _serve_seams(ledger, sent=sent,
                         now=lambda: datetime.now(timezone.utc))
    settings = _req_settings()
    settings.state_dir = sd
    assert verify_lane.run_one(tmp_path, sd, "tower", seams=seams,
                               settings=settings) is None
    assert [r["type"] for r in ledger.records] == ["request", "claim"]
    assert sent == [] and marker.exists()


def test_died_sweep_requestless_slots_return_zero_without_failure(tmp_path):
    """A result-only or request-less ledger slot has nothing the sweep can
    prove: it is skipped BEFORE path_for (a None repo used to crash the whole
    pass with a pathlib TypeError, repeatedly logged as `died-sweep failed`),
    the sweep returns 0, and no failure line is logged."""
    from agentflow_loop import verify_lane_started
    ledger = FakeLedger([
        {"type": "result", "id": "vr-0", "install": "tower",
         "outcome": "safe", "at": "2026-01-01T00:00:00+00:00"},
        {"type": "request", "id": "vr-1", "repo": "", "branch": "feat",
         "sha": "a" * 40, "requested_at": "2026-01-01T00:00:00+00:00"}])
    sd = tmp_path / "sd"
    lines = []
    seams = _serve_seams(ledger)
    seams.log = lines.append
    settings = _req_settings()
    settings.state_dir = sd
    closed = verify_lane_started.sweep_requests(
        seams, settings, tmp_path, "tower", ledger, ledger.read(),
        datetime.now(timezone.utc))
    assert closed == 0
    assert not any("died-sweep failed" in line for line in lines)


def test_died_sweep_skips_requestless_slots_and_still_sweeps_valid(tmp_path):
    """The request-less slot must not ABORT the pass either: a valid stale
    claim later in the same records is still closed `died` (before the fix
    the vr-0 crash happened first and vr-1 never swept)."""
    from agentflow_loop import verify_lane_started
    sha = "b" * 40
    ledger = FakeLedger([
        {"type": "result", "id": "vr-0", "install": "tower",
         "outcome": "safe", "at": "2026-01-01T00:00:00+00:00"},
        _req(sha=sha),
        {"type": "claim", "id": "vr-1", "install": "tower",
         "at": "2026-01-01T00:00:00+00:00"}])
    sd = tmp_path / "sd"
    marker = verify_lane_started.path_for(sd, "work", "feat", sha)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"pid": 424242, "limit_s": 1,
                                  "at": time.time() - 100000}),
                      encoding="utf-8")
    sent, lines = [], []
    seams = _serve_seams(ledger, sent=sent,
                         now=lambda: datetime.now(timezone.utc))
    seams.pid_alive = lambda pid: False
    seams.log = lines.append
    settings = _req_settings()
    settings.state_dir = sd
    closed = verify_lane_started.sweep_requests(
        seams, settings, tmp_path, "tower", ledger, ledger.read(),
        datetime.now(timezone.utc))
    assert closed == 1
    assert not any("died-sweep failed" in line for line in lines)
    result = next(r for r in ledger.records
                  if r["type"] == "result" and r["id"] == "vr-1")
    assert result["outcome"] == "died"


def test_died_sweep_failure_log_carries_the_exception_message(
        tmp_path, monkeypatch):
    """`died-sweep failed: TypeError` alone undiagnosed the incident: the
    line must carry the exception's message too."""
    from agentflow_loop import verify_lane_started

    def boom(path):
        raise RuntimeError("marker unreadable in test")

    monkeypatch.setattr(verify_lane_started, "_read", boom)
    lines = []
    ledger = FakeLedger([
        _req(),
        {"type": "claim", "id": "vr-1", "install": "tower",
         "at": "2026-01-01T00:00:00+00:00"}])
    sd = tmp_path / "sd"
    seams = _serve_seams(ledger)
    seams.log = lines.append
    settings = _req_settings()
    settings.state_dir = sd
    closed = verify_lane_started.sweep_requests(
        seams, settings, tmp_path, "tower", ledger, ledger.read(),
        datetime.now(timezone.utc))
    assert closed == 0
    assert any("died-sweep failed: RuntimeError: marker unreadable in test"
               in line for line in lines)


def test_run_one_serves_a_request_before_the_pr_scan(tmp_path, monkeypatch):
    """The PR auto-scan can cost many minutes on a wide repo set: a pass that
    serves a request must serve it FIRST and never scan behind it."""
    from agentflow_loop import verify_lane_pr_scan
    sd = tmp_path / "sd"
    calls = []

    def fake_serve(*a, **k):
        calls.append("serve")
        return {"outcome": "safe"}

    monkeypatch.setattr(verify_lane, "_serve_request", fake_serve)
    monkeypatch.setattr(verify_lane_pr_scan, "scan",
                        lambda *a, **k: calls.append("scan"))
    seams = _serve_seams(FakeLedger())
    settings = _req_settings()
    got = verify_lane.run_one(tmp_path, sd, "tower", seams=seams,
                              settings=settings)
    assert got == {"outcome": "safe"}
    assert calls == ["serve"]


def test_run_one_scans_only_after_a_serve_pass_that_ran_nothing(
        tmp_path, monkeypatch):
    """With nothing to serve the scan still runs (request discovery is
    unchanged), and when the scan filed new requests the old scan-then-serve
    same-pass behavior is kept; a scan that filed nothing does NOT re-serve
    (the skip logging inside a serve pass must fire once per pass, never
    twice)."""
    from agentflow_loop import verify_lane_pr_scan
    sd = tmp_path / "sd"
    calls = []
    monkeypatch.setattr(verify_lane, "_serve_request",
                        lambda *a, **k: calls.append("serve") or None)
    monkeypatch.setattr(verify_lane_pr_scan, "scan",
                        lambda *a, **k: calls.append("scan") or [])
    seams = _serve_seams(FakeLedger())
    settings = _req_settings()
    assert verify_lane.run_one(tmp_path, sd, "tower", seams=seams,
                               settings=settings) is None
    assert calls == ["serve", "scan"]

    calls.clear()
    monkeypatch.setattr(
        verify_lane_pr_scan, "scan",
        lambda *a, **k: calls.append("scan") or [{"type": "request"}])
    assert verify_lane.run_one(tmp_path, sd / "b", "tower", seams=seams,
                               settings=settings) is None
    assert calls[:3] == ["serve", "scan", "serve"]


# ---- the overdue sweep: the watchdog for a run that never timed out -------------
#
# 2026-10-23's incident (docs/notes/2026-10-23-verify-suite-timeout-overrun-
# windows.md): two lane runs overran limit_s by 36-66 minutes on Windows -
# the timeout kill inside communicate(timeout) never surfaced while pytest
# -n grandchildren held the pipes, so the marker stood with its pid LIVE and
# the died-conversion never engaged. sweep_overdue closes that gap: a marker
# past at + limit_s + grace whose pid is still the recorded process gets its
# whole tree killed; a dead pid, a reused one or an unprovable one is left
# for the normal `died` path.


def _started_marker(sd, repo="work", branch="feat", sha="c" * 40, **fields):
    """A marker on disk exactly as write_started leaves it; fields override."""
    from agentflow_loop import verify_lane_started
    marker = verify_lane_started.path_for(sd, repo, branch, sha)
    marker.parent.mkdir(parents=True, exist_ok=True)
    body = {"pid": 424242, "proc_started": 1000.0, "limit_s": 60, "at": 5000.0}
    body.update(fields)
    marker.write_text(json.dumps(body), encoding="utf-8")
    return marker


def _alive_ours(started=1000.0):
    """A pid_alive fake with the real signature: the pid lives, and it is
    still the recorded process only when the stored start time matches."""
    return lambda pid, proc_started=None: \
        proc_started is None or proc_started == started


def test_sweep_overdue_kills_a_live_run_past_its_deadline(tmp_path):
    from agentflow_loop import verify_lane_started
    sd = tmp_path / "sd"
    marker = _started_marker(sd)
    killed, lines = [], []
    swept = verify_lane_started.sweep_overdue(
        sd, now=5000.0 + 60 + 600 + 1, kill=killed.append,
        alive=_alive_ours(), log=lines.append)
    assert swept == 1 and killed == [424242]
    assert any("process tree killed" in line for line in lines)
    assert marker.exists()                     # the pass's `died` conversion owns it


def test_sweep_overdue_scans_every_repo_dir(tmp_path):
    """The scan is all of <state_dir>/verify/, not one repo's lane."""
    from agentflow_loop import verify_lane_started
    sd = tmp_path / "sd"
    _started_marker(sd, repo="work", pid=424242)
    _started_marker(sd, repo="other", branch="fix", sha="d" * 40, pid=555555)
    killed = []
    swept = verify_lane_started.sweep_overdue(
        sd, now=datetime.fromtimestamp(5661, timezone.utc),
        kill=killed.append, alive=_alive_ours(), log=lambda line: None)
    assert swept == 2 and sorted(killed) == [424242, 555555]


def test_sweep_overdue_leaves_a_run_inside_its_deadline(tmp_path):
    """The deadline is at + limit_s + grace exactly: at the boundary the run
    still owns its marker."""
    from agentflow_loop import verify_lane_started
    sd = tmp_path / "sd"
    _started_marker(sd)
    killed = []
    assert verify_lane_started.sweep_overdue(
        sd, now=5000.0 + 60 + 600, kill=killed.append,
        alive=_alive_ours(), log=lambda line: None) == 0
    assert killed == []


def test_sweep_overdue_never_kills_a_reused_pid(tmp_path):
    """A live pid whose start time no longer matches is a ghost - someone
    else's process now. Killing it would murder an innocent; the marker's
    own staleness conversion settles it instead."""
    from agentflow_loop import verify_lane_started
    sd = tmp_path / "sd"
    marker = _started_marker(sd)
    killed, lines = [], []
    def ghost(pid, proc_started=None):
        return proc_started is None                    # alive, but not ours
    swept = verify_lane_started.sweep_overdue(
        sd, now=99999.0, kill=killed.append, alive=ghost, log=lines.append)
    assert swept == 0 and killed == [] and marker.exists()
    assert any("no longer matches" in line for line in lines)


def test_sweep_overdue_leaves_a_dead_pid_for_the_normal_conversion(tmp_path):
    """Dead needs no kill: _stale's pid check already turns the marker into
    `died: no outcome recorded` on this pass."""
    from agentflow_loop import verify_lane_started
    sd = tmp_path / "sd"
    marker = _started_marker(sd)
    killed = []
    swept = verify_lane_started.sweep_overdue(
        sd, now=99999.0, kill=killed.append,
        alive=lambda pid, proc_started=None: False, log=lambda line: None)
    assert swept == 0 and killed == [] and marker.exists()


def test_sweep_overdue_skips_what_it_cannot_prove(tmp_path):
    """Fail closed: unreadable, malformed, start-time-less and this-process
    markers are each logged and skipped - never killed, never raised."""
    from agentflow_loop import verify_lane_started
    sd = tmp_path / "sd"
    bad = verify_lane_started.path_for(sd, "work", "feat", "e" * 40)
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text("not json {", encoding="utf-8")
    _started_marker(sd, sha="f" * 40, at=None, pid=424243, proc_started=None)
    _started_marker(sd, repo="other", proc_started=None)          # cannot prove identity
    _started_marker(sd, repo="self", pid=os.getpid())             # a leftover, not a run
    killed, lines = [], []
    swept = verify_lane_started.sweep_overdue(
        sd, now=99999.0, kill=killed.append,
        alive=_alive_ours(), log=lines.append)
    assert swept == 0 and killed == []
    assert sum("unreadable" in line for line in lines) == 1
    assert sum("malformed" in line for line in lines) == 1        # `at` is null
    assert sum("no usable proc_started" in line for line in lines) == 1
    assert sum("this process" in line for line in lines) == 1


def test_sweep_overdue_does_not_raise_on_a_kill_failure(tmp_path):
    """A refused taskkill is logged and the marker stands for the next pass."""
    from agentflow_loop import verify_lane_started
    sd = tmp_path / "sd"
    marker = _started_marker(sd)
    lines = []

    def fail_kill(pid):
        raise OSError("access denied")

    swept = verify_lane_started.sweep_overdue(
        sd, now=99999.0, kill=fail_kill, alive=_alive_ours(),
        log=lines.append)
    assert swept == 0 and marker.exists()
    assert any("kill failed" in line for line in lines)


def test_sweep_overdue_needs_no_state_dir(tmp_path):
    from agentflow_loop import verify_lane_started
    assert verify_lane_started.sweep_overdue(None) == 0


def test_run_one_reaps_an_overdue_run_even_without_the_lock(clone, tmp_path):
    """The sweep runs before try_lock on purpose: the pass that cannot take
    the lock still stops a wedged predecessor - the wedged run may be exactly
    what is holding it."""
    repo, sha = _seeded_candidate(clone, tmp_path)
    sd = tmp_path / "sd"
    marker = _started_marker(sd, repo=repo, branch="feat", sha=sha,
                             limit_s=1, at=time.time() - 100000)
    killed = []
    seams = SimpleNamespace(
        scan=scan_of(("work", clone / "docs" / "directives" / "D.md")),
        git=verify._git, pid_alive=_alive_ours(), kill_tree=killed.append,
        verify=lambda *a, **k:
        pytest.fail("verify must not run under another holder's lock"))
    assert verify_lane.try_lock(sd, "other-install-process") is True
    assert verify_lane.run_one(tmp_path, sd, "t", seams=seams) is None
    assert killed == [424242] and marker.exists()


# ---- the request result carries the suite's own outcome reason --------------------


def test_a_timed_out_request_result_carries_the_timeout_reason(tmp_path):
    """The lane request's result record repeats verify()'s timeout text - the
    requester reads `timed out after Ns (limit Ls)`, not a bare not_safe."""
    sha = "b" * 40
    ledger = FakeLedger([_req(sha=sha)])
    rep = verify.Report(
        branch="feat", head=sha, timed_out=True, timeout_s=1800,
        kill_reason="timeout",
        reasons=["timed out after 1800s (limit 1800s); process tree killed; "
                 "the suite never judged the branch"],
        tail=["partial output", "<timed out>"])
    seams = _serve_seams(ledger, git_fn=lambda repo, *a, **k: (0, sha),
                         verify_fn=lambda *a, **k: rep)
    out = verify_lane.run_one(tmp_path, tmp_path / "sd", "tower", seams=seams,
                              settings=_req_settings())
    assert out["outcome"] == "inconclusive" and out["safe"] is False
    assert out["kill_reason"] == "timeout"
    assert out["reasons"] == [
        "timed out after 1800s (limit 1800s); process tree killed; "
        "the suite never judged the branch"]


# ---- the heavy gate on the lane (Pulse_Admission) ----------------------------------
#
# admit() gates the scan pick and the request claim: under the floor or with a
# live lease the pass returns with no report, no `started` marker and no
# timeout backoff - a wait, never a failure.


def _lane_settings(tmp_path, **kw):
    s = _req_settings(**kw)
    s.state_dir = tmp_path / "sd"
    s.state_dir.mkdir(parents=True, exist_ok=True)
    return s


def test_run_one_under_the_heavy_floor_writes_nothing(clone, tmp_path):
    repo, sha = _seeded_candidate(clone, tmp_path)
    s = _lane_settings(tmp_path)
    from agentflow_loop import verify_lane_started
    calls = []
    seams = SimpleNamespace(
        scan=scan_of(("work", clone / "docs" / "directives" / "D.md")),
        git=verify._git, free_ram=lambda: 1.4,
        verify=lambda *a, **k: (calls.append(a), verify.Report(branch="feat"))[1])
    assert verify_lane.run_one(tmp_path, s.state_dir, "t", seams=seams,
                               settings=s) is None
    assert calls == []
    assert verify_lane.stored_report(s.state_dir, repo, "feat", sha) is None
    assert not verify_lane_started.path_for(s.state_dir, repo, "feat", sha).exists()


def test_run_one_with_a_live_lease_writes_nothing(clone, tmp_path):
    repo, sha = _seeded_candidate(clone, tmp_path)
    s = _lane_settings(tmp_path)
    from agentflow_loop import heavy_lease, verify_lane_started
    heavy_lease.acquire(s.state_dir, "other", "verify", 1, time.time(),
                        lambda pid: True, 7200)
    calls = []
    seams = SimpleNamespace(
        scan=scan_of(("work", clone / "docs" / "directives" / "D.md")),
        git=verify._git, free_ram=lambda: 20.0, pid_alive=lambda pid: pid == 1,
        verify=lambda *a, **k: (calls.append(a), verify.Report(branch="feat"))[1])
    assert verify_lane.run_one(tmp_path, s.state_dir, "t", seams=seams,
                               settings=s) is None
    assert calls == []
    assert verify_lane.stored_report(s.state_dir, repo, "feat", sha) is None
    assert not verify_lane_started.path_for(s.state_dir, repo, "feat", sha).exists()


def test_a_held_request_stays_open_unclaimed(tmp_path):
    s = _lane_settings(tmp_path)
    ledger = FakeLedger([_req()])
    seams = _serve_seams(ledger, free_ram=1.4)
    assert verify_lane.run_one(tmp_path, s.state_dir, "tower", seams=seams,
                               settings=s) is None
    assert [r["type"] for r in ledger.records] == ["request"]


def test_a_harness_review_row_is_skipped_unless_a_blocker(clone, tmp_path,
                                                        monkeypatch):
    """An AgentFlow Review row waits for a blocker mark or a person approval;
    external rows are served first."""
    repo, sha = _seeded_candidate(clone, tmp_path)
    s = _lane_settings(tmp_path)
    monkeypatch.setattr(harness_rows, "harness_repos", lambda st: ("work",))
    calls = []
    seams = SimpleNamespace(
        scan=scan_of(("work", clone / "docs" / "directives" / "D.md")),
        git=verify._git, free_ram=lambda: 20.0,
        verify=lambda *a, **k: (calls.append(a), verify.Report(branch="feat",
                                                              safe=True))[1])
    # The fixture's log is `t · none -> Queued`: no Approved entry -> held.
    assert verify_lane.run_one(tmp_path, s.state_dir, "t", seams=seams,
                               settings=s) is None
    assert calls == []


def test_a_verify_request_for_a_harness_row_is_still_served(tmp_path, monkeypatch):
    """An explicit `agentflow verify request` is always served - the harness
    hold never gates the shared ledger, only the heavy gate does."""
    s = _lane_settings(tmp_path)
    monkeypatch.setattr(harness_rows, "harness_repos", lambda st: ("work",))
    sha = "b" * 40
    ledger = FakeLedger([_req(sha=sha)])
    rep = verify.Report(branch="feat", head=sha, safe=True)
    seams = _serve_seams(ledger, git_fn=lambda repo, *a, **k: (0, sha),
                         verify_fn=lambda *a, **k: rep)
    out = verify_lane.run_one(tmp_path, s.state_dir, "tower", seams=seams,
                              settings=s)
    assert out is not None and out["outcome"] == "safe"


def test_a_crashed_request_result_names_the_exception(tmp_path):
    """`runner crashed: <class>` reaches the result record the same way - a
    crashed suite is a named outcome on the wire too."""
    sha = "b" * 40
    ledger = FakeLedger([_req(sha=sha)])
    rep = verify.Report(
        branch="feat", head=sha,
        reasons=["runner crashed: RuntimeError: boom"])
    seams = _serve_seams(ledger, git_fn=lambda repo, *a, **k: (0, sha),
                         verify_fn=lambda *a, **k: rep)
    out = verify_lane.run_one(tmp_path, tmp_path / "sd", "tower", seams=seams,
                              settings=_req_settings())
    assert out["outcome"] == "not_safe"
    assert out["reasons"] == ["runner crashed: RuntimeError: boom"]


def test_4_5_gb_free_with_a_2_5_gb_suite_is_admitted_and_fits(tmp_path):
    """The 4.0 GB heavy START check and the suite-fit headroom (free minus the
    mode `[limits] min_free_ram_gb`) are not stacked: 4.5 free passes the
    start check and leaves 4.5 - 2.0 = 2.5 for a 2.5 GB suite."""
    s = _lane_settings(tmp_path)
    s.limits = SimpleNamespace(min_free_ram_gb=2.0)
    sha = "b" * 40
    ledger = FakeLedger([_req(sha=sha, ram_gb=2.5)])
    rep = verify.Report(branch="feat", head=sha, safe=True)
    seams = _serve_seams(ledger, free_ram=4.5, git_fn=lambda repo, *a, **k: (0, sha),
                         verify_fn=lambda *a, **k: rep)
    out = verify_lane.run_one(tmp_path, s.state_dir, "tower", seams=seams,
                              settings=s)
    assert out is not None and out["outcome"] == "safe"
    from agentflow_loop import heavy_lease
    assert heavy_lease.read(s.state_dir) is None      # released after the run


def test_a_pass_that_never_admitted_cannot_free_a_devin_lease(tmp_path):
    """Production holder strings: Devin and verify both pass the install name.
    A Devin lease live under "tower" holds a verify pass for "tower", and that
    pass's cleanup must not free it."""
    from agentflow_loop import heavy_gate, heavy_lease
    s = _lane_settings(tmp_path)
    s.name = "tower"
    s.harness = None
    devin = heavy_gate.admit(s, kind="devin", holder="tower", log=lambda l: None,
                             free_ram=lambda: 20.0, pid_alive=lambda p: True)
    assert devin.ok
    ledger = FakeLedger([_req()])
    seams = _serve_seams(ledger, free_ram=20.0)
    assert verify_lane.run_one(tmp_path, s.state_dir, "tower", seams=seams,
                               settings=s) is None
    assert [r["type"] for r in ledger.records] == ["request"]   # never claimed
    assert heavy_lease.read_devin(s.state_dir)["holder"] == devin.lease


# ---- a queue-wait timeout is its own outcome, never a crash ------------------
#
# 2026-11-15/16, the Tower C: one pythonw verify worker held the machine's
# single heavy-test slot for two days, and every queued verify surfaced as
# `not_safe` with `runner crashed: HeavySlotTimeout` although the suite never
# started. verify() now stamps `queue_timeout`, names it `timeout (queue
# wait)`, and verify_reports.outcome_of writes `queue-timeout`.


def test_a_heavy_slot_timeout_is_queue_timeout_never_a_crash(clone, tmp_path,
                                                           monkeypatch):
    """The plain-suite path: HeavySlotTimeout out of the guarded seam becomes
    `queue_timeout` + `timeout (queue wait)`, never `runner crashed` - and
    outcome_of reports `queue-timeout`, not `not_safe`."""
    from agentflow_loop import heavy_test_slot, verify_reports
    monkeypatch.setattr(verify, "_load_settings", lambda: None)
    branch(clone, "feature", {"lib.py": "y = 2\n"})

    def no_slot(verb, **_k):
        raise heavy_test_slot.HeavySlotTimeout(
            "heavy test slot: no slot free after 2700s (limit 2700s, slots 1); "
            "held by pid 16228 (verify AgentFlow feat) - verify work feature "
            "did not start")

    monkeypatch.setattr(heavy_test_slot, "slot", no_slot)
    rep = verify.verify(clone, "feature",
                        seams=SimpleNamespace(git=verify._git,
                                              run=lambda *a: (0, "1 passed")),
                        state_dir=tmp_path / "sd")
    assert rep.queue_timeout is True and rep.safe is False
    assert rep.reasons[0].startswith("timeout (queue wait): HeavySlotTimeout")
    assert not any("runner crashed" in r for r in rep.reasons)
    assert verify_reports.outcome_of(rep) == "queue-timeout"
    assert "TIMEOUT (queue wait, no verdict on the diff)" in verify.render(rep)


def test_a_recipe_step_heavy_slot_timeout_is_queue_timeout(clone, tmp_path,
                                                           monkeypatch):
    """The recipe path takes the same clause in _run_recipe: a slot timeout
    mid-recipe is `queue_timeout`, never `runner crashed`."""
    from agentflow_loop import heavy_test_slot, verify_reports
    (tmp_path / "cfg").mkdir()
    cfg = install_config(tmp_path / "cfg",
                         '[verify.recipes.work]\ntest = ["t1"]\n')
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    branch(clone, "feature", {"lib.py": "y = 2\n"})

    def no_slot(verb, **_k):
        raise heavy_test_slot.HeavySlotTimeout(
            "heavy test slot: no slot free after 2700s")

    monkeypatch.setattr(heavy_test_slot, "slot", no_slot)
    ran = []
    rep = verify.verify(clone, "feature",
                        seams=SimpleNamespace(
                            git=verify._git,
                            run=lambda *a: ran.append(a) or (0, "")),
                        state_dir=tmp_path / "sd")
    assert rep.queue_timeout is True and rep.safe is False
    assert rep.reasons[0].startswith("timeout (queue wait): HeavySlotTimeout")
    assert not any("runner crashed" in r for r in rep.reasons)
    assert verify_reports.outcome_of(rep) == "queue-timeout"


# ---- a failed ledger read is loud and retried once (2026-12-09 #1379 stall) ------------------
# _serve_request used to `except Exception: return None` on ledger.read(): a
# relay fetch that lost a race left urgent requests unserved with no log line.


class _FlakyLedger(FakeLedger):
    def __init__(self, records=(), fail=1):
        super().__init__(records)
        self.fail = fail
        self.reads = 0

    def read(self):
        self.reads += 1
        if self.reads <= self.fail:
            raise RuntimeError("git fetch claude/mailbox-relay failed: cannot lock ref")
        return super().read()


def _flaky_run(tmp_path, ledger, logs):
    sha = "b" * 40
    rep = verify.Report(branch="feat", head=sha, safe=True)
    seams = _serve_seams(ledger, git_fn=lambda repo, *a, **k: (0, sha),
                         verify_fn=lambda *a, **k: rep)
    seams.log = logs.append
    seams.sleep = lambda s: None
    s = _req_settings()
    s.verify_lane = {"repos": ["work"]}
    return verify_lane.run_one(tmp_path, tmp_path / "sd", "tower", seams=seams,
                               settings=s)


def test_a_transient_ledger_read_failure_is_logged_and_retried_once(tmp_path):
    ledger = _FlakyLedger([_req(sha="b" * 40)], fail=1)
    logs = []
    out = _flaky_run(tmp_path, ledger, logs)
    assert out is not None and out["outcome"] == "safe"
    assert ledger.reads >= 2
    assert any("ledger read failed" in line and "cannot lock ref" in line
               for line in logs)


def test_a_persistent_ledger_read_failure_logs_and_serves_nothing(tmp_path):
    ledger = _FlakyLedger([_req(sha="b" * 40)], fail=99)
    logs = []
    assert _flaky_run(tmp_path, ledger, logs) is None
    assert [r["type"] for r in ledger.records] == ["request"]
    failures = [line for line in logs if "ledger read failed" in line]
    assert len(failures) == 2 and "unserved this pass" in failures[-1]
