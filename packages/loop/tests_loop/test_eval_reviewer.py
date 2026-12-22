"""Reviewer evals: case loading, the defect-signature grader, a fake-review trial end to
end, infra exclusions, and the recall/false-alarm summary with Wilson intervals."""

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import eval_review as rv
from agentflow_loop import eval_run as er
from agentflow_loop import verify
from tests_loop.test_eval_run import Proc
from tests_loop.test_eval_tasks import git, make_repo


def reviewer(text, seen=None):
    """A fake reviewer: writes `text` as the produced review (the process log)."""
    def launch(cfg, prompt, workdir, log_path):
        if seen is not None:
            seen.append({"prompt": prompt, "commits": subprocess.run(
                ["git", "-C", str(workdir), "rev-list", "--all", "--count"],
                capture_output=True, text=True).stdout.strip()})
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        Path(log_path).write_text(text, encoding="utf-8")
        return Proc(0)
    return launch


def seams(launch, refusals=None):
    return er.Seams(launch=launch, prepare=None, cleanup=None,
                    sessions=lambda wd: [], refusals=refusals or (lambda sid: []),
                    git=verify._git, run=verify._run, sleep=lambda s: None)


def write_case(tasks_dir, case_id, **over):
    d = Path(tasks_dir) / case_id
    d.mkdir(parents=True)
    fields = {"id": case_id, "repo": "DemoRepo", "base_commit": "", "head_commit": "",
              "expected_verdict": "MERGE-AFTER-FIX", "source": "test", "directive": "",
              "diff": "change.patch", "defect": "a known defect", "evidence": "test",
              **{k: v for k, v in over.items() if k in (
                  "repo", "base_commit", "head_commit", "expected_verdict", "source",
                  "directive", "diff", "defect", "evidence")}}
    toml = "".join(f'{k} = "{v}"\n' for k, v in fields.items())
    for sig in over.get("defect_signatures", []):
        toml += "\n[[defect_signatures]]\nfiles = [" + ", ".join(
            f'"{f}"' for f in sig["files"]) + "]\nkeywords = [" + ", ".join(
            f'"{k}"' for k in sig["keywords"]) + "]\n"
    (d / "findings.toml").write_text(toml, encoding="utf-8")
    (d / "directive.md").write_text("# Do the thing\n", encoding="utf-8")
    (d / "change.patch").write_text("", encoding="utf-8")
    return d


@pytest.fixture
def case(tmp_path):
    """A positive reviewer case in a tmp tasks dir."""
    return write_case(tmp_path / "cases", "double-race",
                      defect_signatures=[{"files": ["calc.py"],
                                          "keywords": ["double", "race"]}])


# ---- parsing and grading -----------------------------------------------------------------

def test_verdict_parsing():
    assert rv.parse_verdict("blah\nVERDICT: MERGE\nFINDINGS: none") == "MERGE"
    assert rv.parse_verdict("VERDICT: merge_after_fix\n") == "MERGE-AFTER-FIX"
    assert rv.parse_verdict("VERDICT: MERGE\n...\nVERDICT: REQUEUE\n") == "REQUEUE"
    assert rv.parse_verdict("no verdict here") is None
    assert rv.parse_verdict("") is None


def test_a_signature_needs_every_file_and_one_keyword(case):
    case = rv.load_case(case)
    assert rv.signature_hit(case, "calc.py:12 - the race in double() loses writes")
    assert rv.signature_hit(case, "CALC.PY has a RACE")            # case-insensitive
    assert not rv.signature_hit(case, "calc.py is fine")           # file only
    assert not rv.signature_hit(case, "there is a race")           # keyword only
    assert not rv.signature_hit(case, "")


def test_any_of_several_signatures_is_a_hit(tmp_path):
    d = write_case(tmp_path / "c", "two-defects", defect_signatures=[
        {"files": ["runner.py"], "keywords": ["hidden"]},
        {"files": ["service.py"], "keywords": ["protected"]}])
    case = rv.load_case(d)
    assert rv.signature_hit(case, "service.py nudge lacks the protected-repo guard")
    assert rv.signature_hit(case, "runner.py spawns without hidden-window flags")
    assert not rv.signature_hit(case, "all clean")


def test_grading_positive_and_negative(case, tmp_path):
    pos = rv.load_case(case)
    g = rv.grade_review(pos, "calc.py:12 - double() has a race\nVERDICT: MERGE-AFTER-FIX")
    assert g == {"verdict": "MERGE-AFTER-FIX", "recall_hit": True, "false_alarm": None}
    g = rv.grade_review(pos, "looks good\nVERDICT: MERGE")
    assert g["recall_hit"] is False and g["verdict"] == "MERGE"
    d = write_case(tmp_path / "n", "clean-case", expected_verdict="MERGE", defect="")
    neg = rv.load_case(d)
    assert rv.grade_review(neg, "VERDICT: MERGE")["false_alarm"] is False
    assert rv.grade_review(neg, "VERDICT: MERGE-AFTER-FIX\nFINDINGS: - x")["false_alarm"]
    assert rv.grade_review(neg, "VERDICT: REQUEUE")["false_alarm"] is True
    # a produced review with no parseable verdict still counts as an alarm on a negative
    assert rv.grade_review(neg, "I looked carefully and it seems fine")["false_alarm"]


def test_loading_and_selecting_cases(tmp_path):
    write_case(tmp_path / "c", "b-case")
    write_case(tmp_path / "c", "a-case", expected_verdict="MERGE", defect="")
    cases = rv.select(tmp_path / "c")
    assert [c["id"] for c in cases] == ["a-case", "b-case"]
    assert [c["id"] for c in rv.select(tmp_path / "c", ids=("b-case",))] == ["b-case"]
    assert {r["id"] for r in rv.listing(tmp_path / "c")} == {"a-case", "b-case"}
    with pytest.raises(er.RunError, match="unknown reviewer case"):
        rv.select(tmp_path / "c", ids=("nope",))


def test_a_named_suite_file_orders_reviewer_cases(tmp_path):
    write_case(tmp_path / "c", "b-case")
    write_case(tmp_path / "c", "a-case", expected_verdict="MERGE", defect="")
    (tmp_path / "suites").mkdir()
    (tmp_path / "suites" / "reviewer.txt").write_text("b-case\na-case\n", encoding="utf-8")
    assert [c["id"] for c in rv.select(tmp_path / "c", suite="reviewer")] == [
        "b-case", "a-case"]


def test_harvest_case_materializes_the_dispatch_time_directive(tmp_path):
    repo = make_repo(tmp_path)
    base = git(repo, "rev-parse", "HEAD^1")
    head = git(repo, "rev-parse", "HEAD^2")
    d = write_case(tmp_path / "c", "harvested", base_commit=base, head_commit=head,
                   source="Merge pull request #7", directive="docs/directives/Add_Double_Directive.md")
    rv.harvest_case(repo, d)
    text = (d / "directive.md").read_text(encoding="utf-8")
    assert "Add `double(x)`" in text and "queue:start" not in text
    patch = (d / "change.patch").read_text(encoding="utf-8")
    assert "def double" in patch and "diff --git" in patch


# ---- a fake review trial end to end -------------------------------------------------------

def _real_case(tmp_path):
    """A case whose base/head are the synthetic repo's real base/merge-head commits."""
    repo = make_repo(tmp_path)
    base = git(repo, "rev-parse", "HEAD^1")
    head = git(repo, "rev-parse", "HEAD^2")
    d = write_case(tmp_path / "c", "double-race", base_commit=base, head_commit=head,
                   defect_signatures=[{"files": ["calc.py"], "keywords": ["double"]}])
    rv.harvest_case(repo, d)
    return repo, rv.load_case(d)


def test_a_hit_trial_sees_the_diff_committed_as_head(tmp_path):
    repo, case = _real_case(tmp_path)
    seen = []
    text = ("Read the diff. FINDINGS:\n- calc.py:6 - double() loses a race\n\n"
            "VERDICT: MERGE-AFTER-FIX\n")
    [t] = rv.run_reviews([case], er.Config("claude"), k=1, max_credits=None,
                         repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
                         seams=seams(reviewer(text, seen)), say=lambda s: None)
    assert t.recall_hit is True and t.verdict == "MERGE-AFTER-FIX" and t.produced
    assert seen[0]["commits"] == "2"                       # base + the commit under review
    assert seen[0]["prompt"].startswith(rv.REVIEW_PREAMBLE)
    assert "findings.toml" not in seen[0]["prompt"]        # the run never sees ground truth
    line = (tmp_path / "out" / rv.REVIEW_EVALS_FILE).read_text(encoding="utf-8")
    rec = json.loads(line.splitlines()[0])
    assert rec["task"] == "double-race" and rec["recall_hit"] is True


def test_a_clean_review_on_a_negative_case(tmp_path):
    repo = make_repo(tmp_path)
    base, head = git(repo, "rev-parse", "HEAD^1"), git(repo, "rev-parse", "HEAD^2")
    d = write_case(tmp_path / "c", "clean", base_commit=base, head_commit=head,
                   expected_verdict="MERGE", defect="", directive="")
    rv.harvest_case(repo, d)
    case = rv.load_case(d)
    [t] = rv.run_reviews([case], er.Config("claude"), k=1, max_credits=None,
                         repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
                         seams=seams(reviewer("VERDICT: MERGE\nFINDINGS: none\n")),
                         say=lambda s: None)
    assert t.false_alarm is False and t.recall_hit is None
    [t2] = rv.run_reviews([case], er.Config("claude:other"), k=1, max_credits=None,
                          repos={"DemoRepo": repo}, out_dir=tmp_path / "out2",
                          seams=seams(reviewer("VERDICT: MERGE-AFTER-FIX\n- calc.py: x\n")),
                          say=lambda s: None)
    assert t2.false_alarm is True


def test_review_md_in_the_checkout_beats_the_log(tmp_path):
    repo, case = _real_case(tmp_path)

    def writes_file(cfg, prompt, workdir, log_path):
        (workdir / "review.md").write_text(
            "VERDICT: MERGE-AFTER-FIX\n- calc.py:9 - double() races\n", encoding="utf-8")
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        Path(log_path).write_text("noise with no verdict", encoding="utf-8")
        return Proc(0)
    [t] = rv.run_reviews([case], er.Config("claude"), k=1, max_credits=None,
                         repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
                         seams=seams(writes_file), say=lambda s: None)
    assert t.recall_hit is True and t.verdict == "MERGE-AFTER-FIX"


def test_infra_trials_leave_both_denominators(tmp_path):
    repo, case = _real_case(tmp_path)
    died = seams(lambda *a: Proc(1))                        # nonzero exit, no review text
    [t] = rv.run_reviews([case], er.Config("claude"), k=1, max_credits=None,
                         repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
                         seams=died, say=lambda s: None)
    assert t.recall_hit is False and t.produced is False   # recorded, graded a miss...
    [s] = rv.summarize(rv.load_reviews(tmp_path / "out" / rv.REVIEW_EVALS_FILE))
    assert s.positives == 0 and s.infra == 1               # ...but excluded from recall
    refused = seams(reviewer("VERDICT: MERGE\n"), refusals=lambda sid: ["exec x: Rejected"])
    refused.sessions = lambda wd: [SimpleNamespace(id="s1", credits=0, acu=0,
                                                   last_activity=1)]
    [t2] = rv.run_reviews([case], er.Config("claude:next"), k=1, max_credits=None,
                          repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
                          seams=refused, say=lambda s: None)
    assert t2.refused == 1 and t2.note.startswith("refused:")
    rows = rv.summarize(rv.load_reviews(tmp_path / "out" / rv.REVIEW_EVALS_FILE))
    by_cfg = {s.config: s for s in rows}
    assert by_cfg["claude:next"].infra == 1 and by_cfg["claude:next"].positives == 0


def test_resume_and_say_lines(tmp_path):
    repo, case = _real_case(tmp_path)
    said = []
    rv.run_reviews([case], er.Config("claude"), k=2, max_credits=None,
                   repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
                   seams=seams(reviewer("VERDICT: MERGE-AFTER-FIX\ncalc.py double race\n")),
                   say=said.append)
    assert len(said) == 2 and "HIT" in said[0]
    out = rv.run_reviews([case], er.Config("claude"), k=2, max_credits=None,
                         repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
                         seams=seams(reviewer("x")), say=said.append)
    assert out == []                                       # k trials already recorded


# ---- summary and the CLI -------------------------------------------------------------------

def _rec(task, config, **kw):
    return {"task": task, "config": config, "trial": 1,
            "expected_verdict": kw.pop("expected", "MERGE"), "produced": True,
            "exit": 0, "refused": 0, "minutes": 1.0, "credits": 0.0, "note": "",
            **kw}


def test_summarize_recall_alarms_and_wilson():
    recs = [_rec("p1", "c", expected="MERGE-AFTER-FIX", recall_hit=True),
            _rec("p2", "c", expected="REQUEUE", recall_hit=False),
            _rec("p3", "c", expected="MERGE-AFTER-FIX", produced=False, recall_hit=None,
                 false_alarm=None, note="timed out after 5 min"),
            _rec("n1", "c", false_alarm=False),
            _rec("n2", "c", false_alarm=True),
            _rec("p1", "d", expected="MERGE-AFTER-FIX", recall_hit=True)]
    [c, d] = rv.summarize(recs)
    assert (c.positives, c.hits, c.misses) == (2, 1, 1)
    assert (c.negatives, c.false_alarms, c.clean) == (2, 1, 1)
    assert c.infra == 1 and c.trials == 5
    got = c.as_dict()
    assert got["recall"] == 0.5 and got["false_alarm_rate"] == 0.5
    assert got["recall_ci95"] == [0.095, 0.905]             # wilson(1, 2)
    assert got["false_alarm_ci95"] == [0.095, 0.905]
    from agentflow_loop import eval_stats
    assert rv.wilson is eval_stats.wilson                   # reused, not reimplemented
    assert d.positives == 1 and d.as_dict()["recall"] == 1.0


def test_report_and_results_main(tmp_path, capsys):
    f = tmp_path / "review_evals.jsonl"
    f.write_text("\n".join(json.dumps(r) for r in [
        _rec("p", "claude", expected="MAF", recall_hit=True),
        _rec("n", "claude", false_alarm=False)]) + "\n", encoding="utf-8")
    assert rv.results_main(SimpleNamespace(file=str(f), json=False)) == 0
    out = capsys.readouterr().out
    assert "recall" in out and "false-alarm" in out and "100% [21%-100%]" in out
    assert rv.results_main(SimpleNamespace(file=str(f), json=True)) == 0
    rows = json.loads(capsys.readouterr().out)
    assert rows[0]["recall"] == 1.0 and rows[0]["false_alarm_rate"] == 0.0


def test_run_main_wiring(tmp_path, capsys):
    args = SimpleNamespace(tasks=str(tmp_path / "nowhere"), task=None,
                           reviewer_suite=None, workspace=str(tmp_path),
                           out=str(tmp_path / "o"), config="claude", k=1,
                           max_credits=None, timeout=1.0, keep=False)
    assert rv.main(args) == 1 and "no reviewer cases selected" in capsys.readouterr().out


def test_the_shipped_reviewer_suite_loads_and_is_complete():
    """The real docs/evals/reviewer_tasks suite: >=7 positives, >=3 negatives, every
    positive carrying a defect_signature, every case with evidence."""
    from agentflow_loop.config import REPO_ROOT
    tasks_dir = Path(REPO_ROOT) / "docs" / "evals" / "reviewer_tasks"
    cases = rv.select(tasks_dir, suite="reviewer")
    ids = [c["id"] for c in cases]
    pos = [c for c in cases if c["expected_verdict"].upper() != "MERGE"]
    neg = [c for c in cases if c["expected_verdict"].upper() == "MERGE"]
    assert len(pos) >= 7 and len(neg) >= 3
    assert ids == ["overseer-terminal-cmd-quoting", "unattended-refusals-approve-gate",
                   "local-fastpath-claim-race", "run-nudge-hidden-subprocess",
                   "followup-promote-path-escape", "delegate-requeue-protected-set-status",
                   "devin-quota-sqlite-fallback", "small-fixes-4-clean-merge",
                   "memory-package-clean-merge", "memory-scope-policy-clean-merge"]
    for c in cases:
        d = Path(c["_dir"])
        assert (d / "change.patch").stat().st_size > 50, c["id"]
        assert c["directive"].strip() and "queue:start" not in c["directive"]
        assert c["evidence"].strip() and c["source"].strip()
    for c in pos:
        assert c["defect_signatures"], c["id"]
        assert all(sig["files"] and sig["keywords"] for sig in c["defect_signatures"])
    for c in neg:
        assert not c.get("defect_signatures")
