"""Directive bodies for the quality-floor kinds: each states its never-rules and
ends with the repo's own suite command as the 0-failed / 0-skipped verification."""

from agentflow_loop import backlog, directive_text


def build(kind, check="uv run pytest -q", **kw):
    paths = kw.pop("paths", ())
    detail = kw.pop("detail", "the suite output tail")
    title = kw.pop("title", f"R: a {kind} finding")
    finding = backlog.Finding(kind, "R", kw.pop("key", "k"), title, paths, detail=detail)
    return directive_text.build(finding, {"max_files": 3}, check=check)


def test_failing_test_directive_forbids_deleting_or_skipping_the_test():
    text = build("failing-test")
    low = text.lower()
    assert "never" in low and "delete" in low and "skip" in low
    assert "uv run pytest -q" in text
    assert "0 failed, 0 skipped" in text
    assert "<!-- check: uv run pytest -q -->" in text


def test_skipped_test_directive_demands_zero_skipped_and_no_re_skip():
    text = build("skipped-test")
    low = text.lower()
    assert "never" in low and "re-skip" in low
    assert "0 skipped" in text
    assert "uv run pytest -q" in text


def test_coverage_directive_scopes_to_one_module_and_reports_before_after():
    text = build("coverage-below-target", key="src/pkg/alpha.py",
                 paths=("tests/test_alpha.py",))
    low = text.lower()
    assert "tests/test_alpha.py" in text
    assert "one module" in low
    assert "before" in low and "after" in low
    assert "0 failed, 0 skipped" in text
    assert "<!-- check: uv run pytest -q -->" in text


def test_the_check_marker_carries_the_repo_suite_command_not_a_default():
    text = build("failing-test", check="cd ts && npx vitest run")
    assert "<!-- check: cd ts && npx vitest run -->" in text
    assert "cd ts && npx vitest run" in text


def test_untested_module_renders_the_fenced_verification_section_before_the_escape_hatch():
    text = build("untested-module", check="uv run pytest -q tests/test_mod.py",
                 paths=("src/pkg/mod.py",))
    expected = ("## Verification\n\n```\nuv run pytest -q tests/test_mod.py\n```\n\n"
                "## 5. If the finding is wrong")
    assert expected in text
    assert "<!-- check: uv run pytest -q tests/test_mod.py -->" in text


def test_every_generated_work_kind_renders_the_fenced_check_section():
    for kind in directive_text.BODIES:
        if kind == "missing-direction":
            continue                         # the owner question sheet keeps ## 3. Verification
        text = build(kind, check="uv run pytest -q", paths=("src/pkg/mod.py",))
        assert "## Verification\n\n```\nuv run pytest -q\n```\n\n" in text, kind


TEST_WRITING_KINDS = ("untested-module", "coverage-below-target", "failing-test",
                      "skipped-test")


def test_every_test_writing_kind_names_the_policy_command(tmp_path):
    """2026-09-22: a generated directive said 'python -m pytest -q' in a uv repo,
    the agent probed interpreters, hit a refusal and died. Every kind that writes
    or fixes tests must verify with the repo's declared suite command - and the
    text must forbid reaching for anything else."""
    for kind in TEST_WRITING_KINDS:
        text = build(kind, check="uv run pytest -q", paths=("src/pkg/mod.py",))
        assert "uv run pytest -q" in text, kind
        assert "<!-- check: uv run pytest -q -->" in text, kind
        flat = " ".join(text.lower().split())
        assert ("run exactly this command to verify; do not run builds, "
                "type-checkers, process listings or other commands") in flat, kind


def test_missing_roadmap_teaches_the_colon_rule():
    """2026-09-22: three drafted roadmaps (RFD_IT_Services_Site, Portfolio, and
    one repaired by hand) failed to parse because a scalar like
    `title: Phase 2: x` carried an unquoted colon. The generated directive must
    teach the fix."""
    text = build("missing-roadmap", check="git status --porcelain")
    flat = " ".join(text.lower().split())
    assert "any value containing a colon must be quoted" in flat
    assert ">-` folded block" in flat


def test_the_exact_command_sentence_survives_without_a_policy_check():
    """No suite declared: the fallback still applies and the prohibition on other
    commands is what keeps the run from probing its way into a refusal."""
    text = build("untested-module", check=None, paths=("src/pkg/mod.py",))
    flat = " ".join(text.lower().split())
    assert ("run exactly this command to verify; do not run builds, "
            "type-checkers, process listings or other commands") in flat


def test_the_policy_citation_names_no_install_specific_path():
    """2026-09-22, Tower_Audit_Board_Install: the header hardcoded
    `Portfolio/backlog_policy.yaml` - the laptop's private policy path. Every
    directive the Tower generated would have cited a file that does not exist
    there (its policy lives at the state-dir default). The text names the
    install's policy, never one machine's repo path."""
    text = build("untested-module", paths=("src/pkg/mod.py",))
    assert "the install's `backlog_policy.yaml`" in text
    assert "Portfolio/" not in text


# --- missing-direction: a question sheet, not a work order ----------------------

from agentflow_board import direction
from agentflow_loop import directive_lint
from tests_loop.test_directive_lint_checks import _ctx, _P


def _missing_direction():
    finding = backlog.Finding("missing-direction", "Repo", "direction",
                              "Repo: 0 of 6 direction questions answered",
                              ("docs/DIRECTION.md",))
    return directive_text.build(finding, {"why": "w", "max_files": 2})


def test_the_missing_directive_sheet_carries_all_six_questions_verbatim():
    text = _missing_direction()
    for key, (prompt, _options) in direction.QUESTIONS.items():
        assert prompt in text, key


def test_the_missing_directive_sheet_names_both_answer_paths_and_the_skip_note():
    text = _missing_direction()
    assert "agentflow direction ask Repo" in text
    assert "direction Repo = " in text
    flat = " ".join(text.lower().split())
    assert "skip" in flat and "not asked again" in flat


def test_the_missing_directive_sheet_lists_the_choice_options():
    text = _missing_direction()
    for options in (direction.AUDIENCES, direction.HOURS_PER_WEEK, direction.STAKES):
        for option in options:
            assert option in text


def test_the_missing_directive_sheet_has_no_rules_block_and_no_check():
    """Nobody dispatches it: no "Rules for this run" and no check marker for the
    pre-check to run."""
    text = _missing_direction()
    assert "Rules for this run" not in text
    assert "<!-- check:" not in text


def test_the_missing_directive_sheet_lints_clean_for_verification():
    """2026-10-08: the seven generated `Auto_missing-direction` sheets were 7 of
    the lint's 21 new `verification-missing` errors. The sheet is done when the
    interview is, so it names `direction show` - the command whose last line
    reads `unanswered: none - all six answered`."""
    text = _missing_direction()
    assert "uv run agentflow direction show Repo" in text
    assert directive_lint._verification_section(text, _P, _ctx()) == []


# --- missing-roadmap inlines the repo's direction answers -----------------------


def _roadmap_finding():
    return backlog.Finding("missing-roadmap", "Repo", "roadmap", "Repo has no roadmap",
                           ("docs/ROADMAP.md",))


def test_missing_roadmap_inlines_the_direction_answers():
    d = direction.Direction(
        purpose="A studio that ships small playable games.",
        done_when=["Every published game has a way back to the arcade."],
        do_not=["Never publish a build Robert has not seen."],
        audience="players", hours_per_week="1-3", stakes="medium")
    text = directive_text.build(_roadmap_finding(), {"why": "w", "max_files": 2},
                                direction=d)
    for needle in ("purpose: A studio that ships small playable games.",
                   "Every published game has a way back to the arcade.",
                   "Never publish a build Robert has not seen.",
                   "audience: players", "hours_per_week: 1-3", "stakes: medium"):
        assert needle in text
    flat = " ".join(text.lower().split())
    assert "milestones come from `done_when`" in flat
    assert "verbatim" in flat and "do_not" in text
    assert "must not contradict `purpose`" in flat or "not contradict `purpose`" in flat


def test_missing_roadmap_marks_unanswered_fields():
    d = direction.Direction(purpose="A demo repo.", stakes="low")
    text = directive_text.build(_roadmap_finding(), {"why": "w", "max_files": 2},
                                direction=d)
    assert "purpose: A demo repo." in text and "stakes: low" in text
    assert "(unanswered)" in text
    assert "not been interviewed" not in text


def test_missing_roadmap_says_not_interviewed_without_answers():
    for d in (None, direction.Direction()):
        text = directive_text.build(_roadmap_finding(), {"why": "w", "max_files": 2},
                                    direction=d)
        flat = " ".join(text.lower().split())
        assert ("this repo has not been interviewed; draft from the repo's own "
                "evidence and do not invent intent") in flat


def test_missing_roadmap_says_not_interviewed_for_an_invalid_block():
    d = direction.Direction(errors=["version must be 1 - an unknown version is an error, not a guess"])
    text = directive_text.build(_roadmap_finding(), {"why": "w", "max_files": 2},
                                direction=d)
    assert "not been interviewed" in text
