"""The review pre-check runs the free pr-precheck (register PC-02) before the
directive's check command: a rule broken in the tree blocks without spending a
full suite or a model review; anything else stays a fact."""

from pathlib import Path

from agentflow_loop import precheck
from agentflow_loop.pr_precheck import Finding, Report
from tests_loop.test_precheck import seams, settings, trigger, workdir

DIRECTIVE = "# D\n\n<!-- check: fake test -->\n"


def _with_pre(report, calls=None, **kw):
    s = seams(run=(0, "10 passed\n"), **kw)

    def pre(repo_path, head, base):
        if calls is not None:
            calls.append((repo_path, head, base))
        return report
    s.pr_precheck = pre
    return s


def _report(*findings):
    return Report(ref="abc123", base="main", findings=list(findings))


def test_an_oversized_file_blocks_before_the_check_command_runs(tmp_path):
    s = _with_pre(_report(Finding("size", "error", "a.py is 640 lines (limit 600)",
                                  "split it", blocking=True)))
    v = precheck.review(trigger(tmp_path, workdir=workdir(tmp_path)), DIRECTIVE,
                        settings(tmp_path), s)
    assert v.kind == "block"
    assert v.reason == "pre-check: a.py is 640 lines (limit 600) -> split it"
    assert s.calls["run"] == []                      # the full suite never started


def test_the_hook_reads_the_triggers_head_sha_and_base(tmp_path):
    calls = []
    precheck.review(trigger(tmp_path, workdir=workdir(tmp_path)), DIRECTIVE,
                    settings(tmp_path), _with_pre(_report(), calls))
    assert calls == [(Path(tmp_path) / "R", "abc123", "main")]


def test_non_blocking_findings_are_facts_and_the_review_goes_on(tmp_path):
    s = _with_pre(_report(
        Finding("base", "error", "merging main in conflicts: x.py", "merge main"),
        Finding("base", "warn", "80 commits behind main", "merge main"),
        Finding("structural", "error", "structural tests failed: ERROR t.py", "fix")))
    v = precheck.review(trigger(tmp_path, workdir=workdir(tmp_path)), DIRECTIVE,
                        settings(tmp_path), s)
    assert v.kind == "pass"
    assert "pre-check error: merging main in conflicts: x.py" in v.facts
    assert "pre-check warn: 80 commits behind main" in v.facts
    assert s.calls["run"]                            # the check command still ran


def test_a_failed_pre_check_run_is_no_reason_to_stall(tmp_path):
    v = precheck.review(trigger(tmp_path, workdir=workdir(tmp_path)), DIRECTIVE,
                        settings(tmp_path), _with_pre(None))
    assert v.kind == "pass"


def test_the_install_can_turn_it_off(tmp_path):
    calls = []
    s = _with_pre(_report(Finding("size", "error", "big", "split", blocking=True)), calls)
    v = precheck.review(trigger(tmp_path, workdir=workdir(tmp_path)), DIRECTIVE,
                        settings(tmp_path, review={"pr_precheck": False}), s)
    assert v.kind == "pass" and calls == []


def test_seams_without_the_hook_skip_it(tmp_path):
    v = precheck.review(trigger(tmp_path, workdir=workdir(tmp_path)), DIRECTIVE,
                        settings(tmp_path), seams(run=(0, "10 passed\n")))
    assert v.kind == "pass" and not any(f.startswith("pre-check") for f in v.facts)


def test_the_real_seam_returns_a_report_or_none(tmp_path, monkeypatch):
    s = precheck.default_seams(None)
    assert s.pr_precheck(tmp_path, "HEAD", "main") is None or hasattr(
        s.pr_precheck(tmp_path, "HEAD", "main"), "findings")

    def boom(*a, **k):
        raise RuntimeError("x")
    from agentflow_loop import pr_precheck
    monkeypatch.setattr(pr_precheck, "precheck", boom)
    assert s.pr_precheck(tmp_path, "HEAD", "main") is None


def test_a_repo_without_the_structural_tests_gets_no_noise_fact(tmp_path):
    s = _with_pre(_report(Finding("structural", "warn",
                                  "none of the structural test targets exist in this tree")))
    v = precheck.review(trigger(tmp_path, workdir=workdir(tmp_path)), DIRECTIVE,
                        settings(tmp_path), s)
    assert v.kind == "pass" and not any(f.startswith("pre-check") for f in v.facts)
