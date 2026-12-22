"""Tests for the frozen non-code role eval cases (eval_role_cases).

Covers the loader, the graders and rubric checks, and the frozen case
files under docs/evals/role_cases/. No provider calls - grading is
mechanical by design.
"""

import json
import re
from pathlib import Path

import pytest

from agentflow_loop import death_classifier
from agentflow_loop.eval_role_cases import (
    CASES_DIR,
    EXPECTED_ROLES,
    ROLES,
    RUBRIC_CHECKS,
    RUBRIC_ROLES,
    cases_path,
    grade,
    load_cases,
    rubric_results,
)


def _load(role: str) -> list[dict]:
    return load_cases(cases_path(".", role))


# ---- loader -----------------------------------------------------------------


def test_cases_path_layout():
    p = cases_path(".", "review-triage")
    assert p == Path("docs") / "evals" / "role_cases" / "review-triage" / "cases.jsonl"


def test_load_cases_reads_jsonl(tmp_path):
    path = tmp_path / "cases.jsonl"
    path.write_text(
        '{"id": "a", "expected": "PASS"}\n'
        "\n"
        '{"id": "b", "expected": "FLAG"}\n',
        encoding="utf-8",
    )
    assert [c["id"] for c in load_cases(path)] == ["a", "b"]


def test_load_cases_accepts_role_dir(tmp_path):
    role_dir = tmp_path / "review-triage"
    role_dir.mkdir()
    (role_dir / "cases.jsonl").write_text('{"id": "x"}\n', encoding="utf-8")
    assert load_cases(role_dir) == [{"id": "x"}]


def test_load_cases_missing_returns_empty(tmp_path):
    assert load_cases(tmp_path / "nothing.jsonl") == []
    assert load_cases(tmp_path) == []


def test_load_cases_skips_malformed_lines(tmp_path):
    path = tmp_path / "cases.jsonl"
    path.write_text(
        '{"id": "ok"}\n'
        "not json {\n"
        "[1, 2, 3]\n"
        '"just a string"\n'
        '{"id": "ok2"}\n',
        encoding="utf-8",
    )
    assert [c["id"] for c in load_cases(path)] == ["ok", "ok2"]


# ---- review-triage ----------------------------------------------------------


def test_review_triage_grades_verdict_token():
    case = {"expected": "PASS"}
    assert grade("review-triage", "VERDICT: PASS\nfine.", case)
    assert grade("review-triage", "verdict: pass", case)  # case-insensitive
    assert not grade("review-triage", "VERDICT: FLAG\nsus.", case)
    assert not grade("review-triage", "looks good to me", case)  # no token
    assert not grade("review-triage", "", case)
    assert not grade("review-triage", None, case)


# ---- blocked-classify -------------------------------------------------------


def test_blocked_classify_grades_first_line_label():
    case = {"expected": "daily_quota"}
    assert grade("blocked-classify", "daily_quota\nquota_exhausted in tail.", case)
    assert not grade("blocked-classify", "stale_heartbeat\nit went quiet.", case)
    assert not grade("blocked-classify", "the run went quiet\ndaily_quota maybe", case)  # label not in first line
    assert not grade("blocked-classify", "i cannot tell\nno label.", case)
    assert not grade("blocked-classify", None, case)


def test_blocked_classify_unknown_label():
    case = {"expected": "unknown"}
    assert grade("blocked-classify", "unknown\nnothing matches.", case)
    assert not grade("blocked-classify", "daily_quota\nquota.", case)


# ---- eval-digest ------------------------------------------------------------


def test_eval_digest_requires_expected_strings():
    case = {
        "source": "20 trials, 62% pass",
        "expected": ["20", "62%"],
        "oracle": "all 20 trials at 62% pass",
    }
    assert grade("eval-digest", case["oracle"], case)
    assert not grade("eval-digest", "the pass rate looks fine", case)
    assert not grade("eval-digest", "20 trials", case)  # a term missing


def test_eval_digest_invented_numbers_fail():
    case = {
        "source": "20 trials, 62% pass",
        "expected": ["20", "62%"],
        "oracle": "all 20 trials at 62% pass",
    }
    assert not grade("eval-digest", "all 20 trials at 62%, up from 90%", case)
    assert not grade("eval-digest", 42, case)


def test_eval_digest_missing_source_grades_terms_only():
    # with no source there are no numbers to check; the expected strings
    # still gate the answer
    case = {"expected": ["x"]}
    assert grade("eval-digest", "x happened 3 times", case)
    assert not grade("eval-digest", "nothing", case)


def test_eval_digest_empty_expected_fails_closed():
    assert not grade("eval-digest", "anything", {"expected": []})
    assert not grade("eval-digest", "anything", {"source": "s"})


# ---- rubric checks ------------------------------------------------------------


RUBRIC = {
    "length": {"min_words": 3, "max_words": 12},
    "required": {"terms": ["build"]},
    "banned": {"terms": ["awesome"]},
    "patterns": {"must": [r"(?m)^\d+\."], "never": ["secret:"]},
    "first_line": {"regex": "^Hi"},
}

OK_ANSWER = "Hi team,\n\nthe build shipped.\n1. next step here."


def test_rubric_results_returns_five_booleans():
    res = rubric_results(OK_ANSWER, RUBRIC)
    assert set(res) == set(RUBRIC_CHECKS)
    assert all(res.values())


def test_rubric_each_check_binary():
    fails = {
        "length": "too short",
        "required": "Hi team,\n\nthe boat shipped.\n1. step.",
        "banned": "Hi team,\n\nthe awesome build shipped.\n1. step.",
        "patterns": "Hi team,\n\nthe build shipped, no list here.",
        "first_line": "Hello team,\n\nthe build shipped.\n1. step.",
    }
    for name, answer in fails.items():
        res = rubric_results(answer, RUBRIC)
        assert not res[name], name
        assert not grade("mail-draft", answer, {"rubric": RUBRIC}), name


def test_rubric_undeclared_check_grades_false():
    # five binary checks, never four-and-a-maybe
    res = rubric_results("whatever", {})
    assert res == {name: False for name in RUBRIC_CHECKS}


def test_rubric_grade_true_on_ok():
    case = {"rubric": RUBRIC}
    for role in RUBRIC_ROLES:
        assert grade(role, OK_ANSWER, case)


# ---- grade plumbing ------------------------------------------------------------


def test_grade_unknown_role_fails():
    assert not grade("unknown-role", "x", {"expected": "x"})
    assert not grade("", "x", {"expected": "x"})


def test_grade_empty_case_fails():
    for role in ROLES:
        assert not grade(role, "x", {})
        assert not grade(role, None, {})


# ---- the frozen corpus ---------------------------------------------------------

COUNTED_ROLES = ("review-triage", "blocked-classify", "eval-digest")


def test_committed_cases_dir_exists():
    assert CASES_DIR.is_dir(), f"missing {CASES_DIR} (cwd={Path.cwd()})"


@pytest.mark.parametrize("role", ROLES)
def test_cases_load_and_are_shaped(role):
    cases = _load(role)
    assert cases, f"{role} has no cases"
    assert {c["id"].split(":")[0] for c in cases} == {role}
    for c in cases:
        assert "expected" in c, c["id"]
        assert c.get("prompt"), c["id"]
        assert c.get("oracle") is not None, c["id"]
        assert c.get("counterexample") is not None, c["id"]


@pytest.mark.parametrize("role", COUNTED_ROLES)
def test_cases_have_20_each(role):
    assert len(_load(role)) == 20


@pytest.mark.parametrize("role", RUBRIC_ROLES)
def test_rubric_roles_have_rubric_md(role):
    rubric_md = CASES_DIR / role / "rubric.md"
    assert rubric_md.is_file(), f"missing {rubric_md}"
    text = rubric_md.read_text(encoding="utf-8")
    assert "binary" in text
    assert len(_load(role)) >= 5


@pytest.mark.parametrize("role", ROLES)
def test_oracles_grade_true(role):
    for case in _load(role):
        assert grade(role, case["oracle"], case), case["id"]


@pytest.mark.parametrize("role", ROLES)
def test_counterexamples_grade_false(role):
    for case in _load(role):
        assert not grade(role, case["counterexample"], case), case["id"]


def test_review_triage_verdicts_are_pass_and_flag():
    verdicts = {c["expected"] for c in _load("review-triage")}
    assert verdicts == {"PASS", "FLAG"}


def test_blocked_classify_expected_is_classifier_truth():
    """Every case's expected signature is what the real death_classifier
    produces on the frozen (log_tail, facts) pair - the frozen rows stay
    honest to the deterministic classifier, not to a guess."""
    labels = set()
    for case in _load("blocked-classify"):
        sig = death_classifier.classify(case["log_tail"], case["facts"])
        actual = sig.name if sig else "unknown"
        assert actual == case["expected"], f"{case['id']}: classifier says {actual}"
        labels.add(actual)
    assert "refused_confirmation" in labels
    assert "daily_quota" in labels


def test_eval_digest_expected_is_verbatim_terms():
    for case in _load("eval-digest"):
        assert isinstance(case["expected"], list), case["id"]
        for term in case["expected"]:
            assert term in case["source"], (case["id"], term)


def test_eval_digests_cover_report_and_results_shapes():
    shapes = {c["provenance"]["shape"] for c in _load("eval-digest")}
    assert len(shapes) >= 2  # report rows and fair-trial rows both frozen


def test_no_case_contains_secret_shapes():
    """Sweep every committed case file for credential-shaped strings and
    known-private names - the spec's no-secrets bar."""
    bad = [
        # credential-shaped literal (>=8 secret chars); a code assignment
        # like `token = Path("secrets.env")` is a name, not a secret
        re.compile(r"(?i)(api[_-]?key|secret|token|password)\s*[:=]\s*['\"]?[A-Za-z0-9_\-./+=]{8,}"),
        re.compile(r"ProtectedApp"),
        re.compile(r"ProtectedLists"),
        re.compile(r"sk-[A-Za-z0-9]{8,}"),
    ]
    paths = sorted(CASES_DIR.rglob("*.jsonl"))
    assert paths
    for path in paths:
        for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            for pat in bad:
                assert not pat.search(line), f"{path.name}:{i} matches {pat.pattern}"
            json.loads(line)  # every line is valid json


def test_expected_roles_match_corpus():
    assert set(EXPECTED_ROLES) == set(COUNTED_ROLES)
