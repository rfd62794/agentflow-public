"""reviewer_report.parse: the reviewer_json contract's loud half, plus the
persona split - reviewer and verifier no longer render the same voice."""

import pytest

from agentflow_agents import registry, specs
from agentflow_loop import reviewer_report
from agentflow_loop.reviewer_report import ReportError

DEFS = registry.DEFS_DIR


def test_a_valid_payload_round_trips():
    payload = {"verdict": "SAFE",
               "concerns": [{"file": "a.py", "line": 12, "severity": "high",
                             "cause_class": "builder"}]}
    assert reviewer_report.parse(
        'verdict follows\n{"verdict": "SAFE", "concerns": [{"file": "a.py", '
        '"line": 12, "severity": "high", "cause_class": "builder"}]}') == payload


def test_prose_and_fences_around_the_object_are_accepted():
    text = ('Here is the review.\n```json\n{"verdict": "needs_changes", '
            '"concerns": []}\n```')
    assert reviewer_report.parse(text)["verdict"] == "NEEDS_CHANGES"


def test_a_bad_verdict_raises():
    with pytest.raises(ReportError, match="SAFE or NEEDS_CHANGES"):
        reviewer_report.parse('{"verdict": "MAYBE", "concerns": []}')
    with pytest.raises(ReportError, match="no JSON object"):
        reviewer_report.parse("looks good to me")


def test_a_bad_severity_raises():
    with pytest.raises(ReportError, match="severity"):
        reviewer_report.parse('{"verdict": "SAFE", "concerns": [{"file": "a.py",'
                              ' "line": 1, "severity": "critical",'
                              ' "cause_class": "builder"}]}')


def test_a_bad_cause_class_raises():
    with pytest.raises(ReportError, match="cause_class"):
        reviewer_report.parse('{"verdict": "SAFE", "concerns": [{"file": "a.py",'
                              ' "line": 1, "severity": "low",'
                              ' "cause_class": "guessing"}]}')


def test_a_concern_without_file_or_line_raises():
    for body in ('{"file": "a.py", "line": null, "severity": "low",'
                 ' "cause_class": "other"}',
                 '{"line": 3, "severity": "low", "cause_class": "other"}',
                 '{"severity": "low", "cause_class": "other"}'):
        with pytest.raises(ReportError, match="file and line"):
            reviewer_report.parse(
                '{"verdict": "SAFE", "concerns": [' + body + ']}')


def test_other_is_an_accepted_cause_class():
    got = reviewer_report.parse('{"verdict": "NEEDS_CHANGES", "concerns": ['
                                '{"file": "x.md", "line": 9, "severity": "medium",'
                                ' "cause_class": "other"}]}')
    assert got["concerns"][0]["cause_class"] == "other"


def test_the_reviewer_and_verifier_no_longer_render_the_same_persona():
    reviewer = specs.load_manifest(DEFS / "personas" / "change-reviewer.md")
    verifier_persona = specs.load_manifest(DEFS / "personas" / "verifier.md")
    assert reviewer.body.strip() != verifier_persona.body.strip()
    assert "reviewer_json" in reviewer.body
    reviewer_agent = specs.load_manifest(DEFS / "agents" / "reviewer.yaml")
    verifier_agent = specs.load_manifest(DEFS / "agents" / "verifier.yaml")
    assert reviewer_agent.persona == "change-reviewer"
    assert verifier_agent.persona == "verifier"
