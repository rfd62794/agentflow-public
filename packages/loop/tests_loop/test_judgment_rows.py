"""Judgment_Rows_Ask_Claude_Directive: the row convention - write, parse, the
lane rule, the answer contract, and the lint exemption on the fixture."""
from datetime import datetime
from pathlib import Path

import pytest

from agentflow_loop import judgment_rows
from directive_queue_mcp import queue_block as qb

NOW = datetime(2026, 10, 10, 9, 0)
FIXTURE = Path(__file__).parent / "fixtures" / "Judgment_sample_Directive.md"


def write(tmp_path, **kw):
    args = dict(slug="lane-pick", question="Which lane answers?",
                evidence="one line of log",
                options=("Haiku answers", "Sonnet answers"),
                asked_by="devin-overseer-tower", lane="haiku", now=NOW)
    args.update(kw)
    slug = args.pop("slug")
    return judgment_rows.write(tmp_path / "DemoRepo", slug, **args)


def test_write_lands_the_row_queued_for_claude(tmp_path):
    path = write(tmp_path)
    assert path == tmp_path / "DemoRepo" / "docs" / "directives" / \
        "Judgment_lane-pick_Directive.md"
    state = qb.parse(path.read_text(encoding="utf-8"))
    assert (state.status, state.assigned_to, state.policy, state.model) == \
        ("Queued", "claude", "judgment", "haiku")
    text = path.read_text(encoding="utf-8")
    for heading in ("## Question", "## Evidence", "## Options",
                    "## Asked by", "## Answer"):
        assert heading in text


def test_parse_round_trips_the_fields(tmp_path):
    j = judgment_rows.parse(write(tmp_path).read_text(encoding="utf-8"))
    assert j.question == "Which lane answers?"
    assert j.options == ("Haiku answers", "Sonnet answers")
    assert j.asked_by == "devin-overseer-tower"
    assert j.lane == "haiku"


def test_is_judgment_needs_the_prefix_and_the_policy(tmp_path):
    path = write(tmp_path)
    state = qb.parse(path.read_text(encoding="utf-8"))
    assert judgment_rows.is_judgment(path, state)
    # A Judgment_-named file with no policy row is a file, not a question.
    plain = qb.render(qb.QueueState("Queued", "claude"))
    assert not judgment_rows.is_judgment(path, qb.parse(plain))
    assert not judgment_rows.is_judgment(path, None)
    # And an ordinary directive is never a judgment, prefix or no prefix check.
    other = tmp_path / "DemoRepo" / "docs" / "directives" / "Phase_1.md"
    assert not judgment_rows.is_judgment_path(other)


def test_bounds_refuse_loudly(tmp_path):
    with pytest.raises(judgment_rows.JudgmentError):
        write(tmp_path, slug="bad slug!")
    with pytest.raises(judgment_rows.JudgmentError):
        write(tmp_path, question="  ")
    with pytest.raises(judgment_rows.JudgmentError):
        write(tmp_path, options=("only one",))
    with pytest.raises(judgment_rows.JudgmentError):
        write(tmp_path, options=tuple(f"option {i}" for i in range(5)))
    with pytest.raises(judgment_rows.JudgmentError):
        write(tmp_path, evidence="x" * 6145)
    with pytest.raises(judgment_rows.JudgmentError):
        write(tmp_path, asked_by="")


def test_choose_lane_picks_haiku_only_for_the_small_question():
    small = judgment_rows.choose_lane("pick one", "short", ("a", "b"), "sonnet")
    assert small == "haiku"
    # A design-flavoured question, three options, or big evidence all take the default.
    assert judgment_rows.choose_lane("should we redesign this?", "short",
                                     ("a", "b"), "sonnet") == "sonnet"
    assert judgment_rows.choose_lane("pick", "x" * 2048, ("a", "b"), "sonnet") == "sonnet"
    # opus/fable are never an answer: an out-of-lane default collapses to sonnet.
    assert judgment_rows.choose_lane("pick", "", ("a", "b", "c"), "opus") == "sonnet"
    assert judgment_rows.choose_lane("pick", "", ("a", "b", "c"), "fable") == "sonnet"


def test_prompt_carries_the_contract_parse_answer_reads(tmp_path):
    j = judgment_rows.parse(write(tmp_path).read_text(encoding="utf-8"))
    p = judgment_rows.prompt(j, "DemoRepo")
    assert "Which lane answers?" in p and "one line of log" in p
    assert "1. Haiku answers" in p and "2. Sonnet answers" in p
    assert '"option"' in p and "Do not edit files" in p


def test_parse_answer_reads_the_last_json_object():
    text = ('reasoning\n{"option": 1, "verdict": "old"}\nmore\n'
            '{"option": 2, "verdict": "pick sonnet", "reasoning": "better"}')
    assert judgment_rows.parse_answer(text)["option"] == 2
    assert judgment_rows.parse_answer("no json at all") is None
    assert judgment_rows.parse_answer('{"unrelated": true}') is None
    assert judgment_rows.parse_answer("{broken") is None


def test_answer_body_and_apply_answer_fill_the_answer_section(tmp_path):
    path = write(tmp_path)
    text = path.read_text(encoding="utf-8")
    j = judgment_rows.parse(text)
    answer = {"option": 2, "verdict": "pick sonnet",
              "reasoning": "better calibrated", "follow_up_directive": ""}
    body = judgment_rows.answer_body(j, answer, "sonnet", 4, 12.5)
    new = judgment_rows.apply_answer(text, body)
    assert "**Option 2** - pick sonnet" in new
    assert "Lane: sonnet, turns: 4, seconds: 12.5" in new
    # The queue block survives untouched beside the answer.
    state = qb.parse(new)
    assert (state.status, state.policy) == ("Queued", "judgment")
    # A file with no ## Answer section is an error the caller reports.
    assert judgment_rows.apply_answer("# plain\n", body) is None
    assert judgment_rows.chosen_option(j, answer) == "Sonnet answers"
    assert judgment_rows.chosen_option(j, {"option": 0}) == "none"


def test_the_fixture_lints_with_no_errors():
    from agentflow_loop import directive_lint
    result = directive_lint.lint(FIXTURE)
    assert result.ok, [f"{f.code}: {f.message}" for f in result.errors]
    # A question has no Verification commands - the judgment exemption holds.
    assert "verification-missing" not in {f.code for f in result.findings}
