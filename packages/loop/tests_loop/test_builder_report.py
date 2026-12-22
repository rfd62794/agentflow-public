"""The builder_report contract (Persona_Upgrade child 1): the JSON shape,
claims_vs_log, and the verify pass's "Mechanical check:" prefix."""

import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_agents import specs
from agentflow_loop import builder_report, directive_text, specialists

NOW = datetime(2026, 10, 18, 10, 0)

GOOD = {
    "files_changed": ["a/b.py"],
    "commands": [{"cmd": "uv run pytest -q a.py", "exit": 0}],
    "tests": {"command": "uv run pytest -q a.py", "passed": 12, "failed": 0, "skipped": 0},
    "deviations": [],
    "blocked": None,
    "depends_on": {"declared": [], "unmet": []},
}

LOG = """\
$ uv run pytest -q a.py
............                                                            [100%]
12 passed in 0.41s
wrote a/b.py
"""


# --- parse -----------------------------------------------------------------


def test_a_valid_report_round_trips():
    text = "did the work\n\n" + json.dumps(GOOD)
    assert builder_report.parse(text) == GOOD


@pytest.mark.parametrize("field", builder_report.FIELDS)
def test_a_missing_field_raises_report_error_naming_it(field):
    bad = {k: v for k, v in GOOD.items() if k != field}
    with pytest.raises(builder_report.ReportError, match=field):
        builder_report.parse(json.dumps(bad))


@pytest.mark.parametrize("field,bad", [
    ("files_changed", "a/b.py"),
    ("commands", {"cmd": "uv run pytest -q a.py"}),
    ("tests", [12]),
    ("deviations", "none"),
    ("blocked", 7),
    ("depends_on", []),
])
def test_a_mistyped_field_raises_report_error_naming_it(field, bad):
    report = dict(GOOD, **{field: bad})
    with pytest.raises(builder_report.ReportError, match=field):
        builder_report.parse(json.dumps(report))


def test_the_last_json_object_wins_and_prose_is_ignored():
    first = dict(GOOD, deviations=["first"])
    last = dict(GOOD, deviations=["last"])
    text = ("run notes\n" + json.dumps(first) + "\nmore prose\n"
            + json.dumps(last) + "\ntrailing prose")
    assert builder_report.parse(text)["deviations"] == ["last"]


def test_a_wrapped_report_is_not_mistaken_for_the_last_object():
    text = json.dumps(GOOD) + "\n" + json.dumps({"wrapper": GOOD})
    with pytest.raises(builder_report.ReportError, match="files_changed"):
        builder_report.parse(text)


def test_no_json_object_is_a_report_error():
    with pytest.raises(builder_report.ReportError):
        builder_report.parse("the run went fine, no json here")


# --- claims_vs_log -----------------------------------------------------------


def test_a_fully_supported_report_has_no_issues():
    assert builder_report.claims_vs_log(GOOD, LOG) == []


def test_a_command_absent_from_the_log_is_an_issue():
    report = dict(GOOD, commands=[{"cmd": "uv run pytest -q z.py", "exit": 0}])
    assert builder_report.claims_vs_log(report, LOG) == \
        ["command never appears in the log: uv run pytest -q z.py"]


def test_a_pytest_count_without_a_matching_summary_line_is_an_issue():
    report = dict(GOOD, tests={**GOOD["tests"], "passed": 99})
    assert builder_report.claims_vs_log(report, LOG) == \
        ['tests.passed=99 has no "99 passed" line in the log']


def test_a_files_changed_path_absent_from_the_log_is_an_issue():
    report = dict(GOOD, files_changed=["nope.py"])
    assert builder_report.claims_vs_log(report, LOG) == \
        ["files_changed path appears nowhere in the log: nope.py"]


def test_an_exit_zero_command_followed_by_a_traceback_is_an_issue():
    log = ("$ uv run pytest -q a.py\nTraceback (most recent call last):\n"
           "12 passed in 0.41s\nwrote a/b.py\n")
    assert builder_report.claims_vs_log(GOOD, log) == \
        ["command claims exit 0 but a traceback follows it: uv run pytest -q a.py"]


def test_an_unparsable_report_is_a_single_issue():
    assert builder_report.claims_vs_log("the run went fine", LOG) == \
        ["no builder_report found"]


def test_claims_accepts_the_raw_final_message():
    assert builder_report.claims_vs_log("done\n" + json.dumps(GOOD), LOG) == []


def test_zero_test_counts_need_no_log_line():
    # pytest never prints "0 failed"/"0 skipped"/"0 passed", so a zero claim
    # is unverifiable against the log and is skipped rather than flagged
    zeros = dict(GOOD, tests={"command": "uv run pytest -q a.py",
                              "passed": 0, "failed": 0, "skipped": 0})
    assert builder_report.claims_vs_log(zeros, LOG) == []


# --- mechanical_prefix -------------------------------------------------------


def test_a_supported_report_yields_a_clean_prefix():
    assert builder_report.mechanical_prefix(LOG + json.dumps(GOOD)) == \
        "Mechanical check: no issues\n\n"


def test_the_report_json_is_not_log_evidence_for_its_own_claims():
    report = dict(GOOD, files_changed=["phantom.py"],
                  commands=[{"cmd": "uv run pytest -q ghost.py", "exit": 0}])
    prefix = builder_report.mechanical_prefix("ran it\n" + json.dumps(report))
    assert "command never appears in the log: uv run pytest -q ghost.py" \
        in prefix
    assert "files_changed path appears nowhere in the log: phantom.py" \
        in prefix


def test_a_tail_without_a_report_has_no_prefix():
    assert builder_report.mechanical_prefix("PLAIN LOG TAIL") == ""


# --- the contract pin --------------------------------------------------------


def test_the_contract_is_pinned_in_the_specs_and_the_rules():
    assert "builder_report" in specs.OUTPUTS
    assert "named" in directive_text.RULES
    assert "configured checkout" in directive_text.RULES
    assert "uv run" in directive_text.RULES
    assert "python already on PATH" not in directive_text.RULES


# --- the verify pass ---------------------------------------------------------


def _settings(tmp_path):
    sd = tmp_path / "state"
    return SimpleNamespace(workspace=tmp_path / "ws", state_dir=sd,
                           log_file=sd / "agentflow.log", brief_file=sd / "brief.md",
                           protected=frozenset(), specialist="some.module:Spec",
                           specialists={"enabled": True, "max_per_day": 12})


class _Fake:
    """A specialist plug-in double: ask() records the call and says PASS."""

    def __init__(self):
        self.calls = []

    def ask(self, kind, text):
        self.calls.append((kind, text))
        return True, "PASS"


def _verify_seams(agent, tail):
    d = SimpleNamespace(repo="R", path=Path("X.md"), queue_label="Review",
                        branch="b1")
    return SimpleNamespace(
        specialist=lambda settings: agent,
        budget_ok=lambda settings: True,
        directives=lambda: [d],
        last_runs=lambda: {("r", "x.md"): {"pid": 7, "log": "run.log"}},
        pid_alive=lambda pid, proc_started=None: False,
        read_tail=lambda path, n=3000: tail,
        notify=lambda text: None,
        brief=lambda text: None,
    )


def test_a_bad_report_puts_the_mechanical_check_in_the_verify_prompt(tmp_path):
    bad = dict(GOOD, tests={**GOOD["tests"], "passed": 99})
    tail = "ran it\n" + json.dumps(bad)
    agent = _Fake()
    out = specialists.run(_settings(tmp_path), NOW,
                          seams=_verify_seams(agent, tail))
    assert out["verified"] == ["R/X.md"] and len(agent.calls) == 1
    kind, prompt = agent.calls[0]
    assert kind == "verify"
    assert "\nMechanical check:" in prompt and '"99 passed"' in prompt


def test_a_log_without_a_report_passes_the_tail_unchanged(tmp_path):
    agent = _Fake()
    out = specialists.run(_settings(tmp_path), NOW,
                          seams=_verify_seams(agent, "PLAIN LOG TAIL"))
    assert out["verified"] == ["R/X.md"] and len(agent.calls) == 1
    _kind, prompt = agent.calls[0]
    assert "\nMechanical check:" not in prompt and "PLAIN LOG TAIL" in prompt


def test_the_mechanical_check_fires_on_claims_the_log_lacks(tmp_path):
    report = dict(GOOD, files_changed=["phantom.py"],
                  commands=[{"cmd": "uv run pytest -q ghost.py", "exit": 0}])
    tail = "ran it\n" + json.dumps(report)
    agent = _Fake()
    out = specialists.run(_settings(tmp_path), NOW,
                          seams=_verify_seams(agent, tail))
    assert out["verified"] == ["R/X.md"] and len(agent.calls) == 1
    _kind, prompt = agent.calls[0]
    assert "command never appears in the log: uv run pytest -q ghost.py" \
        in prompt
    assert "files_changed path appears nowhere in the log: phantom.py" \
        in prompt
