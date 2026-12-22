"""judge_prompt.build: the rubric prompt over the review signal - keeps the
three-line answer format, keeps paths and branch names readable through
redact(), never carries the run log."""

from agentflow_loop import judge_prompt as jp
from agentflow_loop import judge_signal as js

DIRECTIVE_TEXT = """\
# A directive

Some preamble about the ask.

## 2. Scope

SCOPE_BODY one required file.

## 8. Report

Status row.

## 7. Completion criteria

CRITERIA_BODY the suite passes.
"""


def _signal(**over):
    fields = {
        "diff_stat": " packages/loop/agentflow_loop/eval_judge.py | 10 +-\n"
                     " 1 file changed, 5 insertions(+), 5 deletions(-)",
        "verify": "branch - directive/eval-framework-directive\n"
                  "suite - 10 passed, 0 failed, 0 skipped\nmerge clean - yes",
        "review": "review verdict - MERGE",
        "branch": "directive/eval-framework-directive",
        "head": "a" * 40, "sources": ("diff", "verify", "review"),
        "empty": False,
    }
    return js.Signal(**{**fields, **over})


def _item(**over):
    return {"repo": "AgentFlow", "directive": "D.md", "label": "accept",
            "directive_text": DIRECTIVE_TEXT, **over}


def test_prompt_carries_the_rubric_and_answer_format():
    prompt = jp.build(_item(), _signal())
    for needle in ("Send it back if ANY of these is true",
                   " A. Verification failed or is missing",
                   " B. The work is incomplete or off-scope",
                   " C. Process failure",
                   "VERDICT: accept | sendback",
                   "SCOPE: kept | crept",
                   "EVIDENCE:"):
        assert needle in prompt


def test_criteria_section_pulls_scope_and_completion_criteria():
    prompt = jp.build(_item(), _signal())
    assert "SCOPE_BODY" in prompt and "CRITERIA_BODY" in prompt
    assert "Some preamble" not in prompt


def test_criteria_falls_back_to_the_directive_head():
    item = _item(directive_text="HEAD_ONLY " + "x" * 3000)
    prompt = jp.build(item, _signal())
    assert "HEAD_ONLY" in prompt and len(prompt) < 9000


def test_paths_and_branch_names_survive_redact():
    prompt = jp.build(_item(), _signal())
    assert "packages/loop/agentflow_loop/eval_judge.py" in prompt
    assert "directive/eval-framework-directive" in prompt


def test_no_name_colon_value_lines_for_signal_fields():
    prompt = jp.build(_item(), _signal())
    # the generic pass masks `name: <16+ token>` - the signal lines are
    # `name - value` so a branch name or a count can never be eaten
    assert "branch:" not in prompt and "suite:" not in prompt
    assert "merge clean - yes" in prompt


def test_a_secret_in_the_review_text_is_still_redacted():
    token = "ghp_" + "x" * 30
    signal = _signal(review=f"finding - f.py:1 - saw {token} in the diff")
    prompt = jp.build(_item(), signal)
    assert token not in prompt


def test_the_run_log_never_enters_the_prompt():
    item = _item(log_tail="NARRATION_MARKER_THE_LOG_TAIL")
    prompt = jp.build(item, _signal())
    assert "NARRATION_MARKER_THE_LOG_TAIL" not in prompt
    assert "transcript" not in prompt.lower()


def test_missing_signal_sections_render_as_none_found():
    prompt = jp.build(_item(), js.Signal())
    assert prompt.count("(none found)") == 3
