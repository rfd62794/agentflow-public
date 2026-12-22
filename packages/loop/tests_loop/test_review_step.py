"""review_step: the structured Claude review after a green stored report
(design B), the removed-tests waiver (design C), and the once-only send-back.

Same fakes as test_verify_lane: real git against a local bare "origin", the
scanner's real parser on real directive files. deps.run_headless is canned
(Claude never launches) and deps.set_status goes through the REAL
queue_block.check_transition - the send-back tests prove the queue's own
edges carry it, not a carve-out.
"""

import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import review_step, verify, verify_lane
from directive_queue_mcp import queue_block, scanner

NOW = datetime(2026, 9, 28, 10, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _release_held_lane_locks(monkeypatch):
    """Same reason as test_verify_lane's: the lane lock is a real QueueLock
    file under this checkout's git common dir; a leaked hold wedges the rest
    of the process. And, as there, the lane name is private per process: under
    `pytest -n N` every xdist worker shares this checkout's common dir, so two
    workers' run_one calls (or the host's own live verify lane) contended the
    one real agentflow-verify-lane.lock and the loser's run_one returned None."""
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
    git(work, "push", "-q", "-u", "origin", "main")
    return work


@pytest.fixture
def clone(tmp_path):
    return make_clone(tmp_path)


def branch(work, name, files, base="main"):
    git(work, "checkout", "-q", "-b", name, f"origin/{base}")
    for path, text in files.items():
        commit(work, path, text, f"{name}: {path}")
    git(work, "push", "-q", "origin", name)
    git(work, "checkout", "-q", "main")


def directive(repo, name, *, status="Review", branch_name="feat", base="main"):
    rows = [f"| Status | {status} |", "| Assigned to | devin |",
            f"| Branch | {branch_name or '-'} |", f"| Base branch | {base} |"]
    table = "\n".join(["| Field | Value |", "|---|---|", *rows])
    path = repo / "docs" / "directives" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"# {name}\n\n<!-- queue:start -->\n## Queue\n\n{table}\n\n"
                    "**Status log**\n- t0 · t · none -> Queued\n<!-- queue:end -->\n",
                    encoding="utf-8")
    return path


def scan_of(*entries):
    parsed = [scanner.parse_directive(repo, path) for repo, path in entries]
    return lambda root: parsed


def settings(tmp_path, review_model=None, review_harness=None):
    sd = tmp_path / "sd"
    lane = {"enabled": True, "review": True}
    if review_model is not None:
        lane["review_model"] = review_model
    if review_harness is not None:
        lane["review_harness"] = review_harness
    return SimpleNamespace(name="t", workspace=tmp_path, state_dir=sd,
                           reviews=sd / "reviews", verify_lane=lane,
                           log_file=sd / "agentflow.log")


def seed(clone, tmp_path, report):
    """A feat branch + Review directive + a stored verify report for its head
    sha: one review-step candidate. Returns the sha."""
    branch(clone, "feat", {"lib.py": "y = 2\n"})
    directive(clone, "D.md", branch_name="feat")
    sha = git(clone, "rev-parse", "origin/feat").strip()
    sd = tmp_path / "sd"
    verify_lane.save_report(sd, "work", "feat", sha,
                            {"repo": "work", "branch": "feat", "file": "D.md",
                             "sha": sha, "outcome": "safe", "safe": True,
                             "line": "safe-merge: verified x", "reasons": [],
                             "conflicts": [], "counts": {"passed": 5},
                             "new_failures": [], "integrity": [],
                             "checked_at": "2026-09-28T09:00:00+00:00", **report})
    return sha


def seams_for(clone):
    return SimpleNamespace(
        scan=scan_of(("work", clone / "docs" / "directives" / "D.md")),
        git=verify._git)


class FakeQueue:
    """deps.set_status over the REAL queue_block.check_transition: a refusal
    comes back {"error": ...} exactly as service.set_status reports it, a
    landed write appends the same log line store renders."""

    def __init__(self):
        self.rows = {}
        self.calls = []

    def seed(self, repo, file, status="Review", log=()):
        self.rows[(repo, file)] = {"status": status, "log": list(log)}

    def set_status(self, repo, file, status, expected, *, note=None, **_):
        self.calls.append((repo, file, status, expected, note))
        row = self.rows.setdefault((repo, file), {"status": expected, "log": []})
        if row["status"] != expected:
            return {"error": f"status changed since you read it: now {row['status']}, "
                             f"expected {expected}"}
        try:
            queue_block.check_transition(row["status"], status, "agentflow-tick",
                                         note=note, log=tuple(row["log"]))
        except queue_block.TransitionError as exc:
            return {"error": str(exc)}
        row["log"].append(f"2026-09-28 10:00 · agentflow-tick · "
                          f"{row['status']} → {status} — {note}")
        row["status"] = status
        return {"status": status}

    def status(self, repo, file):
        return self.rows[(repo, file)]["status"]

    def log(self, repo, file):
        return self.rows[(repo, file)]["log"]


def deps_for(queue, result, seen=None):
    def run_headless(trig):
        if seen is not None:
            seen.append(dict(trig))
        return result, "raw"
    return SimpleNamespace(run_headless=run_headless, set_status=queue.set_status)


GREEN = {"summary": "looks right", "verdict": "MERGE", "details_md": "Ship it.",
         "review": {"verdict": "MERGE", "findings": [], "removed_tests": []}}

BOUNCE = {"summary": "one defect", "verdict": "NEEDS_CHANGES",
          "details_md": "The guard is missing.",
          "review": {"verdict": "NEEDS_CHANGES",
                     "findings": [{"file": "lib.py", "line": 3,
                                   "scenario": "the new flag is never checked"}],
                     "removed_tests": []}}


def test_reviewable_only_for_safe_or_removal_only_reports():
    assert review_step.reviewable({"safe": True})
    assert review_step.reviewable(
        {"safe": False, "reasons": ["integrity: removed tests in t.py: a, b",
                                    "integrity: deleted test file t_old.py"]})
    assert not review_step.reviewable({"safe": False, "reasons": []})
    assert not review_step.reviewable(
        {"safe": False, "reasons": ["integrity: removed tests in t.py: a", "2 failed"]})
    assert not review_step.reviewable(
        {"safe": False, "reasons": ["integrity: new skip marker in t.py"]})


def test_removed_test_names_parses_both_removal_shapes():
    report = {"integrity": ["removed tests in tests/test_a.py: test_one, test_two",
                            "deleted test file tests/test_gone.py",
                            "new skip marker in tests/test_b.py"]}
    assert review_step.removed_test_names(report) == [
        "test_one", "test_two", "tests/test_gone.py"]
    assert review_step.removed_test_names({"integrity": []}) == []


def test_waiver_needs_every_removed_test_named_with_a_replacement_and_reason():
    report = {"integrity": ["removed tests in t.py: test_a_refused, test_b_refused"]}
    partial = {"removed_tests": [{"test": "test_a_refused",
                                  "replacement": "test_a_defers",
                                  "reason": "behaviour renamed"}]}
    ok, missing = review_step.waiver(report, partial)
    assert not ok and missing == ["test_b_refused"]
    full = {"removed_tests": [dict(partial["removed_tests"][0]),
                              {"test": "test_b_refused", "replacement": "test_b_defers",
                               "reason": "behaviour renamed"}]}
    assert review_step.waiver(report, full) == (True, [])
    empty_reason = {"removed_tests": [{"test": "test_a_refused",
                                       "replacement": "test_a_defers", "reason": ""}]}
    assert review_step.waiver(report, empty_reason)[0] is False
    assert review_step.waiver({"integrity": []}, {}) == (True, [])


def test_merge_eligible_is_the_pr_347_shape_done_right():
    """PR #347 (308c46ea): five *_refused_* tests renamed *_defers_*. Only
    three waived keeps it ineligible; all five named with replacements and
    reasons passes."""
    names = [f"test_{x}_refused_x" for x in ("one", "two", "three", "four", "five")]
    report = {"safe": False,
              "reasons": [f"integrity: removed tests in t.py: {', '.join(names)}"],
              "integrity": [f"removed tests in t.py: {', '.join(names)}"]}
    verdict = {"verdict": "MERGE", "findings": [],
               "removed_tests": [{"test": n, "replacement": n.replace("refused", "defers"),
                                  "reason": "renamed for the deferral behaviour change"}
                                 for n in names[:3]]}
    assert not review_step.merge_eligible(report, verdict)
    verdict["removed_tests"] += [
        {"test": n, "replacement": n.replace("refused", "defers"),
         "reason": "renamed for the deferral behaviour change"} for n in names[3:]]
    assert review_step.merge_eligible(report, verdict)
    assert review_step.merge_eligible({"safe": True}, {"verdict": "MERGE_WITH_NITS"})
    assert not review_step.merge_eligible({"safe": True}, {"verdict": "NEEDS_CHANGES"})


def test_merge_eligible_rechecks_a_review_comment_verdict():
    """The gate does not trust its callers: a review-comment verdict passes only
    with a safe report, a login inside the caller's trusted set, and a sha
    equal to the report's - any missing or mismatched field fails closed, and
    an absent or empty trusted set denies every review-comment verdict. A
    peer's safe-merge line is a test result and is refused outright."""
    report = {"safe": True, "sha": "abc1234"}
    verdict = {"source": "review-comment", "login": "tower-gh", "sha": "abc1234",
               "verdict": "MERGE"}
    trusted = frozenset({"tower-gh"})
    assert review_step.merge_eligible(report, verdict, trusted_logins=trusted)
    assert not review_step.merge_eligible(                    # a test result
        report, {**verdict, "source": "peer-comment"}, trusted_logins=trusted)
    assert not review_step.merge_eligible(                    # untrusted login
        report, {**verdict, "login": "someone-else"}, trusted_logins=trusted)
    assert not review_step.merge_eligible(                    # missing login
        report, {**verdict, "login": None}, trusted_logins=trusted)
    assert not review_step.merge_eligible(                    # missing verdict sha
        report, {**verdict, "sha": None}, trusted_logins=trusted)
    assert not review_step.merge_eligible(                    # missing report sha
        {"safe": True}, verdict, trusted_logins=trusted)
    assert not review_step.merge_eligible(                    # sha mismatch
        report, {**verdict, "sha": "def5678"}, trusted_logins=trusted)
    assert not review_step.merge_eligible(                    # unsafe report
        {**report, "safe": False}, verdict, trusted_logins=trusted)
    assert not review_step.merge_eligible(                    # safe absent
        {"sha": "abc1234"}, verdict, trusted_logins=trusted)
    assert not review_step.merge_eligible(report, verdict)    # default: closed
    assert not review_step.merge_eligible(
        report, verdict, trusted_logins=frozenset())


def test_verdict_files_round_trip_and_corrupt_is_absent(tmp_path):
    reviews = tmp_path / "reviews"
    review_step.save_verdict(reviews, "work", "feat/x", "abc123", {"verdict": "MERGE"})
    path = review_step.verdict_path(reviews, "work", "feat/x", "abc123")
    assert path.name == "work--feat_x@abc123.json" and path.is_file()
    assert review_step.stored_verdict(reviews, "work", "feat/x", "abc123") == {"verdict": "MERGE"}
    assert review_step.stored_verdict(reviews, "work", "feat/x", "def456") is None
    path.write_text("not json {", encoding="utf-8")
    assert review_step.stored_verdict(reviews, "work", "feat/x", "abc123") is None
    path.write_text('{"verdict": "NOT_A_VERDICT"}', encoding="utf-8")
    assert review_step.stored_verdict(reviews, "work", "feat/x", "abc123") is None


def test_send_back_note_carries_the_marker_and_the_findings():
    note = review_step.send_back_note(BOUNCE["review"])
    assert note.startswith(queue_block.AUTO_RETRY_MARKER)
    assert "lib.py:3 the new flag is never checked" in note
    assert review_step.send_back_note({"verdict": "NEEDS_CHANGES"}).endswith("no findings listed")


def test_run_one_reviews_a_green_candidate_and_saves_the_verdict(clone, tmp_path):
    sha = seed(clone, tmp_path, {})
    queue, seen = FakeQueue(), []
    queue.seed("work", "D.md", "Review")
    s = settings(tmp_path)
    out = review_step.run_one(s, deps_for(queue, GREEN, seen), seams=seams_for(clone), now=NOW)
    assert out["verdict"] == "MERGE" and out["merge_eligible"] is True
    assert out["sha"] == sha and out["repo"] == "work" and out["branch"] == "feat"
    saved = review_step.stored_verdict(s.reviews, "work", "feat", sha)
    assert saved == out                                        # the JSON landed beside the note
    note = s.reviews / f"work--D@{sha[:7]}.md"
    assert "Review verdict: work / D.md" in note.read_text(encoding="utf-8")
    assert queue.calls == []                                   # a MERGE never touches the queue
    assert seen[0]["model"] == "sonnet"                        # the review lane default
    assert seen[0]["harness"] == "claude"                      # unset review_harness stays claude
    assert "review-step: work/feat @ " in s.log_file.read_text(encoding="utf-8")


def test_run_one_never_overwrites_changes_needed_recorded_while_it_ran(clone, tmp_path):
    sha = seed(clone, tmp_path, {})
    queue = FakeQueue()
    queue.seed("work", "D.md", "Review")
    s = settings(tmp_path)
    deps = deps_for(queue, GREEN, [])
    headless = deps.run_headless

    def recorded_meanwhile(trigger):
        review_step.save_verdict(s.reviews, "work", "feat", sha,
                                 {"verdict": "NEEDS_CHANGES", "sha": sha,
                                  "source": "review-record"})
        return headless(trigger)

    deps.run_headless = recorded_meanwhile
    out = review_step.run_one(s, deps, seams=seams_for(clone), now=NOW)
    assert out["verdict"] == "NEEDS_CHANGES" and out["merge_eligible"] is False
    saved = review_step.stored_verdict(s.reviews, "work", "feat", sha)
    assert saved["verdict"] == "NEEDS_CHANGES" and saved["source"] == "review-record"


def test_run_one_passes_a_configured_review_model(clone, tmp_path):
    seed(clone, tmp_path, {})
    queue, seen = FakeQueue(), []
    queue.seed("work", "D.md", "Review")
    review_step.run_one(settings(tmp_path, review_model="haiku"),
                        deps_for(queue, GREEN, seen), seams=seams_for(clone), now=NOW)
    assert seen[0]["model"] == "haiku"


def test_run_one_passes_a_configured_review_harness(clone, tmp_path):
    """Devin_All_Pipeline_Roles: review_harness=devin routes the same verdict
    contract to the `devin -p` headless; unset stays claude (the green test)."""
    seed(clone, tmp_path, {})
    queue, seen = FakeQueue(), []
    queue.seed("work", "D.md", "Review")
    review_step.run_one(settings(tmp_path, review_harness="devin"),
                        deps_for(queue, GREEN, seen), seams=seams_for(clone), now=NOW)
    assert seen[0]["harness"] == "devin"


def test_run_one_is_none_without_a_report_or_with_a_verdict_already(clone, tmp_path):
    branch(clone, "feat", {"lib.py": "y = 2\n"})
    directive(clone, "D.md", branch_name="feat")
    s = settings(tmp_path)
    queue = FakeQueue()
    out = review_step.run_one(s, deps_for(queue, GREEN), seams=seams_for(clone), now=NOW)
    assert out is None and queue.calls == []                   # no report: not reviewable yet
    sha = git(clone, "rev-parse", "origin/feat").strip()
    verify_lane.save_report(s.state_dir, "work", "feat", sha,
                            {"safe": True, "reasons": [], "integrity": []})
    review_step.save_verdict(s.reviews, "work", "feat", sha, {"verdict": "MERGE"})
    out = review_step.run_one(s, deps_for(queue, GREEN), seams=seams_for(clone), now=NOW)
    assert out is None and queue.calls == []                   # verdict for this sha: done


def test_run_one_skips_a_not_reviewable_report(clone, tmp_path):
    seed(clone, tmp_path, {"safe": False, "reasons": ["2 failed"]})
    queue = FakeQueue()
    out = review_step.run_one(settings(tmp_path), deps_for(queue, GREEN),
                              seams=seams_for(clone), now=NOW)
    assert out is None and queue.calls == []                   # a real defect waits for a push


def test_run_one_returns_none_while_the_lane_lock_is_held(clone, tmp_path):
    seed(clone, tmp_path, {})
    s = settings(tmp_path)
    assert verify_lane.try_lock(s.state_dir, "other-process") is True
    out = review_step.run_one(s, deps_for(FakeQueue(), GREEN),
                              seams=seams_for(clone), now=NOW)
    assert out is None
    verify_lane.release_lock(s.state_dir, "other-process")


def test_needs_changes_sends_back_once_through_the_real_edges(clone, tmp_path):
    """Review -> Blocked -> Queued -> Approved: the first write is any-actor
    with the findings (no marker - a marked Blocked note would poison the
    requeue edge), the next two ride the tick's marker requeue, which the real
    check_transition allows exactly once."""
    seed(clone, tmp_path, {})
    queue = FakeQueue()
    queue.seed("work", "D.md", "Review",
               log=["- 2026-09-28 09:00 · robert · Queued → Approved",
                    "- 2026-09-28 09:05 · dispatcher · Approved → In progress",
                    "- 2026-09-28 09:30 · devin · In progress → Review"])
    out = review_step.run_one(settings(tmp_path), deps_for(queue, BOUNCE),
                              seams=seams_for(clone), now=NOW)
    assert out["verdict"] == "NEEDS_CHANGES" and out["merge_eligible"] is False
    calls = [(status, expected) for _, _, status, expected, _ in queue.calls]
    assert calls == [("Blocked", "Review"), ("Queued", "Blocked"), ("Approved", "Queued")]
    assert queue.status("work", "D.md") == "Approved"
    log = queue.log("work", "D.md")
    blocked, queued, approved = log[-3:]
    assert "Review → Blocked" in blocked and "the new flag is never checked" in blocked
    assert queue_block.AUTO_RETRY_MARKER not in blocked        # the marker must stay out
    assert queue_block.AUTO_RETRY_MARKER in queued             # ...so this edge is legal
    assert queue_block.AUTO_RETRY_MARKER in approved
    text = (tmp_path / "sd" / "agentflow.log").read_text(encoding="utf-8")
    assert "review-step: work/feat @ " in text and "NEEDS_CHANGES" in text


def test_a_second_needs_changes_stays_blocked(clone, tmp_path):
    """The marker already in the log spends the one retry: the Blocked write
    lands with the new findings, the requeue is refused, and the pulse line
    says why."""
    seed(clone, tmp_path, {})
    queue = FakeQueue()
    queue.seed("work", "D.md", "Review",
               log=["- 2026-09-28 09:00 · agentflow-tick · Blocked → Queued — "
                    "auto-retry 1/1: review NEEDS_CHANGES - earlier finding",
                    "- 2026-09-28 09:01 · agentflow-tick · Queued → Approved — "
                    "auto-retry 1/1: review NEEDS_CHANGES - earlier finding",
                    "- 2026-09-28 09:40 · devin · In progress → Review"])
    s = settings(tmp_path)
    out = review_step.run_one(s, deps_for(queue, BOUNCE), seams=seams_for(clone), now=NOW)
    assert out["verdict"] == "NEEDS_CHANGES"
    calls = [(status, expected) for _, _, status, expected, _ in queue.calls]
    assert calls == [("Blocked", "Review"), ("Queued", "Blocked")]   # no third write
    assert queue.status("work", "D.md") == "Blocked"
    assert "second NEEDS_CHANGES" in s.log_file.read_text(encoding="utf-8")


def test_a_missing_or_malformed_review_object_is_never_a_merge(clone, tmp_path):
    for bad in ({"summary": "ok"},                                  # no "review" key at all
                {"summary": "ok", "review": "MERGE"},               # not a dict
                {"summary": "ok", "review": {"verdict": "YEP"}}):   # unknown verdict
        work = tmp_path / f"case{abs(hash(json.dumps(bad, sort_keys=True))) % 997}"
        work.mkdir()
        clone = make_clone(work)
        seed(clone, work, {})
        queue = FakeQueue()
        queue.seed("work", "D.md", "Review")
        s = settings(work)
        out = review_step.run_one(s, deps_for(queue, bad), seams=seams_for(clone), now=NOW)
        assert out["verdict"] == "NEEDS_CHANGES"
        assert out["merge_eligible"] is False
        assert out["findings"][0]["scenario"] == "reviewer returned no structured verdict"
        assert queue.status("work", "D.md") == "Approved"       # the send-back still fired


def test_a_removal_only_report_reaches_the_reviewer_and_the_waiver_decides(clone, tmp_path):
    """Design C's whole point: a report whose only reasons are removed tests
    is not 'unsafe to review' - the verdict decides, and a complete waiver
    makes it merge-eligible."""
    removed = ["test_one", "test_two"]
    sha = seed(clone, tmp_path, {
        "safe": False, "outcome": "not_safe",
        "reasons": [f"integrity: removed tests in t.py: {', '.join(removed)}"],
        "integrity": [f"removed tests in t.py: {', '.join(removed)}"]})
    waived = {"summary": "renames only", "verdict": "MERGE",
              "review": {"verdict": "MERGE", "findings": [],
                         "removed_tests": [{"test": n, "replacement": f"{n}_v2",
                                            "reason": "renamed"} for n in removed]}}
    s = settings(tmp_path)
    out = review_step.run_one(s, deps_for(FakeQueue(), waived),
                              seams=seams_for(clone), now=NOW)
    assert out["merge_eligible"] is True
    assert out["waived"] == removed and out["unwaived"] == []
    saved = review_step.stored_verdict(s.reviews, "work", "feat", sha)
    assert saved["waived"] == removed


def test_trigger_for_carries_the_contract_fields(clone, tmp_path):
    sha = seed(clone, tmp_path, {})
    found = review_step.pending(tmp_path, tmp_path / "sd", tmp_path / "sd" / "reviews",
                                seams_for(clone))
    assert len(found) == 1
    trig = review_step.trigger_for(found[0], tmp_path)
    assert trig["kind"] == "review-verdict"
    assert (trig["repo"], trig["file"], trig["branch"], trig["sha"]) == \
        ("work", "D.md", "feat", sha)
    assert trig["base"] == "main" and trig["workdir"] == str(tmp_path / "work")
    assert trig["integrity"] == "none"


def test_merge_eligible_refuses_a_ledger_verdict_however_independent():
    """source:"ledger" is another install's test run (a.7): it can be the
    verify report, never the review."""
    report = {"safe": True, "sha": "abc1234", "tier": "ledger"}
    verdict = {"source": "ledger", "verifier": "tower",
               "requester": "devin", "sha": "abc1234"}
    assert not review_step.merge_eligible(report, verdict)
    assert not review_step.merge_eligible(report, {**verdict, "verdict": "MERGE"})


def test_salvage_result_rescues_a_bare_verdict_fenced_block():
    """a.8: a ```json block carrying a bare {"verdict": ...} (no contract
    wrapper, no "review" key) still yields a usable review verdict."""
    out = review_step.salvage_result(
        'prose\n```json\n{"verdict": "MERGE_WITH_NITS",'
        ' "findings": [{"file": "x.py", "line": 3, "scenario": "nit"}]}\n```\n')
    assert out is not None
    assert out["review"]["verdict"] == "MERGE_WITH_NITS"
    assert out["review"]["findings"][0]["file"] == "x.py"
    assert out["summary"]                                   # a summary is filled


def test_salvage_result_prefers_the_contract_block_and_still_finds_review():
    """An earlier contract-shaped block plus a trailing verdict-only one:
    the contract fields survive and the bare verdict becomes out["review"]."""
    out = review_step.salvage_result(
        '```json\n{"summary": "did the thing", "details_md": "all good"}\n```\n'
        '```json\n{"verdict": "NEEDS_CHANGES", "findings": []}\n```\n')
    assert out["summary"] == "did the thing"
    assert out["review"]["verdict"] == "NEEDS_CHANGES"


def test_salvage_result_returns_none_without_any_verdict_shape():
    assert review_step.salvage_result("") is None
    assert review_step.salvage_result("no json here") is None
    assert review_step.salvage_result('```json\n{"foo": 1}\n```') is None
    assert review_step.salvage_result(
        '```json\n{"verdict": "MAYBE"}\n```') is None          # not a real verdict
