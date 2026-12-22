"""verify's failure evidence: the capped list/tail/log the records keep, and
the one serial re-run an env-suspect suite earns before a NOT-safe verdict."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import cloud_watch as cw
from agentflow_loop import verify
from agentflow_loop import verify_failure_evidence as vfe
from tests_loop.test_cloud_watch import Fake, NOW, pr, st
from tests_loop.test_verify import branch, make_clone, seams


@pytest.fixture
def clone(tmp_path):
    return make_clone(tmp_path)


def big_out(n_fail, n_err, n_pass, path="tests/test_a.py"):
    """A suite output in the PR #679 shape: hundreds of FAILED/ERROR ids, then
    the summary line (the parsers read FAILED/ERROR ids and counts, in any order)."""
    lines = [f"FAILED {path}::test_{i} - boom" for i in range(n_fail)]
    lines += [f"ERROR {path}::err_{i}" for i in range(n_err)]
    counts = ", ".join(f"{n} {k}" for n, k in
                       ((n_fail, "failed"), (n_pass, "passed"), (n_err, "errors")) if n)
    return "\n".join(lines + [f"{counts} in 100s"])


def test_the_records_keep_the_capped_failure_list_the_tail_and_the_log(clone, tmp_path, monkeypatch):
    monkeypatch.setattr(verify, "_load_settings", lambda: None)
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    # 600 failed of 12,000 collected with no errors sits under the env-suspect
    # thresholds, so the suite still runs exactly once.
    out = "\n".join([f"FAILED tests/test_b.py::t_{i}" for i in range(600)]
                    + [f"suite output line {i}" for i in range(70)]
                    + ["600 failed, 11400 passed in 100s"])
    seen = []
    rep = verify.verify(clone, "feature", seams=seams([out], seen),
                        state_dir=tmp_path / "sd")
    ids, total = vfe.cap(range(600))
    assert len(ids) == 500 and total == 600 and len(seen) == 1
    assert len(rep.failures) == 600 and rep.failures_total == 600
    assert rep.tail == out.splitlines()[-60:]
    assert Path(rep.log) == tmp_path / "sd" / "verify" / "work" / f"{rep.head}.log"
    assert Path(rep.log).read_text(encoding="utf-8").splitlines() == out.splitlines()[-400:]
    ev = json.loads(Path(rep.evidence).read_text(encoding="utf-8"))
    assert len(ev["suite"]["failures"]) == 500 and ev["suite"]["failures_total"] == 600
    assert ev["suite"]["tail"] == rep.tail and ev["suite"]["log"] == rep.log


def test_a_few_plain_failures_earn_no_rerun(clone, tmp_path, monkeypatch):
    monkeypatch.setattr(verify, "_load_settings", lambda: None)
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    out = "FAILED t.py::a\nFAILED t.py::b\nFAILED t.py::c\n3 failed, 7997 passed in 10s\n"
    seen = []
    rep = verify.verify(clone, "feature", seams=seams([out], seen),
                        state_dir=tmp_path / "sd")
    assert len(seen) == 1 and not rep.safe
    assert rep.reasons[0].startswith("3 failed, 0 errors")


def test_an_env_suspect_run_reruns_only_the_failed_ids_once(clone, tmp_path, monkeypatch):
    """The real shape: 247 failed + 85 errors of 8,833. More than 300 ids, so the
    re-run selects their unique files instead, serially (no -n); a clean re-run
    settles the verdict back to safe and the note lives in the log."""
    monkeypatch.setattr(verify, "_load_settings", lambda: None)
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    seen = []
    rep = verify.verify(clone, "feature",
                        seams=seams([big_out(247, 85, 8501), "332 passed in 20s"], seen),
                        state_dir=tmp_path / "sd")
    assert len(seen) == 2
    assert seen[1][0] == verify.DEFAULT_SUITE + ' "tests/test_a.py"' and " -n " not in seen[1][0]
    assert rep.safe, rep.reasons
    assert rep.counts == {"passed": 8833, "failed": 0, "skipped": 0, "error": 0}
    assert rep.failures == []
    assert "env-suspect, reran 332: 0 still fail" in Path(rep.log).read_text(encoding="utf-8")


def test_an_env_suspect_run_with_fewer_ids_reruns_the_ids_themselves(clone, tmp_path, monkeypatch):
    monkeypatch.setattr(verify, "_load_settings", lambda: None)
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    rerun = ("FAILED tests/test_a.py::test_1\nFAILED tests/test_a.py::test_2\n"
             "2 failed, 68 passed in 20s")
    seen = []
    rep = verify.verify(clone, "feature",
                        seams=seams([big_out(50, 20, 4930), rerun], seen),
                        state_dir=tmp_path / "sd")
    assert len(seen) == 2
    cmd = seen[1][0]
    assert cmd.startswith(verify.DEFAULT_SUITE) and '"tests/test_a.py::test_0"' in cmd
    assert '"tests/test_a.py"' not in cmd            # the ids themselves, not the files
    assert rep.reasons[0] == "env-suspect, reran 70: 2 still fail"
    assert rep.failures == ["tests/test_a.py::test_1", "tests/test_a.py::test_2"]
    assert rep.counts["passed"] == 4930 + 68


def test_the_env_suspect_note_leads_the_reasons_and_the_listed_record(clone, tmp_path, monkeypatch):
    monkeypatch.setattr(verify, "_load_settings", lambda: None)
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    rerun = ("FAILED tests/test_a.py::test_1\nFAILED tests/test_a.py::test_2\n"
             "2 failed, 330 passed in 20s")
    rep = verify.verify(clone, "feature",
                        seams=seams([big_out(247, 85, 8501), rerun]),
                        state_dir=tmp_path / "sd")
    note = "env-suspect, reran 332: 2 still fail"
    assert not rep.safe and rep.reasons[0] == note
    assert rep.failures == ["tests/test_a.py::test_1", "tests/test_a.py::test_2"]

    # The same note on the lane's report leads the pulse line and the "listed" record.
    fake = Fake(prs=[pr(7)])
    fake.verify = lambda branch_, base, sha=None: SimpleNamespace(
        head="0" * 39 + "7", safe=False, failures=["t.py::x"] * 600,
        reasons=[note, "2 failed, 0 errors"], line="", log="x.log", tail=["t1", "t2"])
    b = cw.beat(st(tmp_path), tmp_path, seams=fake, now=NOW)
    why = next(s.why for s in b.steps if s.lane == "verify" and s.action == "verified")
    assert why.startswith(note)
    recs = [json.loads(l) for l in
            (tmp_path / "state" / cw.LOG).read_text(encoding="utf-8").splitlines()]
    verified = next(r for r in recs if r["kind"] == "verified")
    assert len(verified["failures"]) == 500 and verified["failures_total"] == 600
    assert verified["log"] == "x.log" and verified["tail"] == ["t1", "t2"]
    listed = next(r for r in recs if r["kind"] == "listed")
    assert listed["reason"].startswith("verify was not safe: " + note)


def test_an_unreadable_rerun_keeps_the_first_runs_numbers(clone, tmp_path, monkeypatch):
    monkeypatch.setattr(verify, "_load_settings", lambda: None)
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    rep = verify.verify(clone, "feature",
                        seams=seams([big_out(247, 85, 8501), "pytest died\n"]),
                        state_dir=tmp_path / "sd")
    assert rep.reasons[0] == "env-suspect, rerun unreadable"
    assert rep.counts["failed"] == 247 and rep.counts["error"] == 85
    assert len(rep.failures) == 332
