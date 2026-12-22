"""Direct unit tests for daily_report_dogfood's state file, directive scan and
Step A/B dog-food loop; the write seams are fakes, never real queue writes."""

import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import daily_report, daily_report_dogfood, followups

NOW = datetime(2026, 10, 18, 12, 0)


def report_for(causes, examples=None):
    """A Report carrying only the fields the dog-food loop reads."""
    return daily_report.Report(
        date="2026-10-18", tz="UTC",
        since_24h=NOW - timedelta(hours=24), since_7d="2026-10-11",
        causes_7d=tuple(causes), cause_examples=dict(examples or {}))


def open_item(n, text):
    return followups.Item(n, NOW, "claude", text)


def dogfood_seams(open_followups=(), add_error=None, promote_error=None):
    """Record-everything fakes with the same signatures as followups.load/add/promote."""
    calls = []
    stored = list(open_followups)
    next_n = max((i.n for i in stored), default=0)

    def load(path):
        calls.append(("load", Path(path).name))
        return list(stored)

    def add(path, text, actor, now, source=None):
        nonlocal next_n
        calls.append(("add", text, actor, source))
        if add_error:
            raise RuntimeError(add_error)
        next_n += 1
        item = followups.Item(next_n, now, actor, text)
        stored.append(item)
        return item

    def promote(path, ids, directive_path, title, actor, now):
        calls.append(("promote", tuple(ids), Path(directive_path).name, title, actor))
        if promote_error:
            raise RuntimeError(promote_error)
        return directive_path

    seams = SimpleNamespace(load_followups=load, add_followup=add,
                            promote_followups=promote)
    return seams, calls


def repo_with_directives(tmp_path):
    root = tmp_path / "repo"
    (root / "docs" / "directives").mkdir(parents=True)
    return root


def test_load_state_treats_missing_invalid_and_non_dict_json_as_empty(tmp_path):
    missing = tmp_path / "missing.json"
    assert daily_report_dogfood._load_state(missing) == {}

    invalid = tmp_path / "invalid.json"
    invalid.write_text("{not json", encoding="utf-8")
    assert daily_report_dogfood._load_state(invalid) == {}

    non_dict = tmp_path / "non-dict.json"
    non_dict.write_text('["refused"]', encoding="utf-8")
    assert daily_report_dogfood._load_state(non_dict) == {}


def test_save_state_writes_a_sorted_json_file_load_state_reads_back(tmp_path):
    path = tmp_path / "nested" / "daily_report.json"
    state = {"z": 1, "promoted": {"refused": "Daily_Report_Refused_Directive.md"}}
    daily_report_dogfood._save_state(path, state)
    assert daily_report_dogfood._load_state(path) == state
    assert json.loads(path.read_text(encoding="utf-8")) == state
    assert path.read_text(encoding="utf-8").endswith("\n")


def test_directive_tracks_matches_the_space_form_of_an_underscored_cause(tmp_path):
    root = repo_with_directives(tmp_path)
    (root / "docs" / "directives" / "Process_Died_Directive.md").write_text(
        "# Reduce process died failures\n", encoding="utf-8")
    assert daily_report_dogfood._directive_tracks(root, "process_died")
    assert not daily_report_dogfood._directive_tracks(root, "stalled")
    assert not daily_report_dogfood._directive_tracks(tmp_path / "missing", "refused")


def test_directive_tracks_skips_a_directive_file_it_cannot_read(tmp_path, monkeypatch):
    root = repo_with_directives(tmp_path)
    broken = root / "docs" / "directives" / "Broken.md"
    broken.write_text("refused\n", encoding="utf-8")
    original = Path.read_text

    def read_text(path, *args, **kwargs):
        if path == broken:
            raise OSError("denied")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    assert not daily_report_dogfood._directive_tracks(root, "refused")


def test_directive_tracks_treats_an_unscanable_folder_as_untracked(tmp_path, monkeypatch):
    root = repo_with_directives(tmp_path)
    folder = root / "docs" / "directives"
    original = Path.glob

    def glob(path, pattern):
        if path == folder:
            raise OSError("denied")
        return original(path, pattern)

    monkeypatch.setattr(Path, "glob", glob)
    assert not daily_report_dogfood._directive_tracks(root, "refused")


def test_followup_text_includes_only_the_first_three_examples():
    report = report_for((), {"refused": ["one", "two", "three", "four"]})
    text = daily_report_dogfood._followup_text("refused", 4, report)
    assert text == ('"refused" is a recurring dispatch failure cause (4x in 7d): '
                    "one; two; three")


def test_followup_text_omits_the_example_tail_when_there_are_none():
    report = report_for((), {})
    assert daily_report_dogfood._followup_text("refused", 4, report) == \
        '"refused" is a recurring dispatch failure cause (4x in 7d)'


def test_followup_text_is_cut_at_the_followup_character_limit():
    report = report_for((), {"refused": ["x" * followups.MAX_TEXT]})
    text = daily_report_dogfood._followup_text("refused", 4, report)
    assert len(text) == followups.MAX_TEXT
    assert text.startswith('"refused" is a recurring dispatch failure cause')


def test_non_actionable_and_below_threshold_causes_produce_no_actions(tmp_path):
    root = repo_with_directives(tmp_path)
    report = report_for((("requeued", 5), ("other", 4), ("refused", 2)))
    seams, calls = dogfood_seams()
    settings = SimpleNamespace(report={"report_promote_count": 3})
    actions = daily_report_dogfood._dogfood(root, report, settings, {}, NOW, seams)
    assert actions == []
    assert calls == [("load", "FOLLOWUPS.md")]


@pytest.mark.parametrize("configured", ["bad", 0, -2])
def test_an_invalid_or_nonpositive_threshold_falls_back_to_the_default(tmp_path, configured):
    root = repo_with_directives(tmp_path)
    report = report_for((("refused", 2),))
    seams, calls = dogfood_seams()
    settings = SimpleNamespace(report={"report_promote_count": configured})
    actions = daily_report_dogfood._dogfood(root, report, settings, {}, NOW, seams)
    assert actions == []
    assert not [c for c in calls if c[0] in ("add", "promote")]


def test_no_settings_means_the_default_threshold_applies(tmp_path):
    root = repo_with_directives(tmp_path)
    report = report_for((("refused", 2),))
    seams, calls = dogfood_seams()
    actions = daily_report_dogfood._dogfood(root, report, None, {}, NOW, seams)
    assert actions == []
    assert not [c for c in calls if c[0] in ("add", "promote")]


def test_a_cause_at_the_configured_threshold_files_then_promotes(tmp_path):
    root = repo_with_directives(tmp_path)
    report = report_for((("refused", 2),), {"refused": ["A/D.md 2026-10-17"]})
    seams, calls = dogfood_seams()
    settings = SimpleNamespace(report={"report_promote_count": 2})
    state = {}
    actions = daily_report_dogfood._dogfood(root, report, settings, state, NOW, seams)
    assert actions == [
        'filed F1: "refused" (2x in 7d)',
        "promoted F1 -> Daily_Report_Refused_Directive.md (Draft)"]
    assert state["promoted"]["refused"] == "Daily_Report_Refused_Directive.md"
    adds = [c for c in calls if c[0] == "add"]
    assert len(adds) == 1
    assert adds[0][1] == ('"refused" is a recurring dispatch failure cause (2x in 7d): '
                          "A/D.md 2026-10-17")
    assert adds[0][2] == "agentflow-report"
    assert adds[0][3] == "daily report 2026-10-18"
    promotes = [c for c in calls if c[0] == "promote"]
    assert promotes == [("promote", (1,), "Daily_Report_Refused_Directive.md",
                         'Daily report: reduce "refused" dispatch failures',
                         "agentflow-report")]


def test_an_open_followup_naming_the_cause_is_promoted_without_a_duplicate(tmp_path):
    root = repo_with_directives(tmp_path)
    report = report_for((("refused", 3),))
    seams, calls = dogfood_seams((open_item(7, 'seen "refused" twice already'),))
    actions = daily_report_dogfood._dogfood(
        root, report, SimpleNamespace(report={}), {}, NOW, seams)
    assert actions == ["promoted F7 -> Daily_Report_Refused_Directive.md (Draft)"]
    assert not [c for c in calls if c[0] == "add"]
    assert [c for c in calls if c[0] == "promote"] == [
        ("promote", (7,), "Daily_Report_Refused_Directive.md",
         'Daily report: reduce "refused" dispatch failures', "agentflow-report")]


def test_step_a_files_only_the_top_two_but_step_b_promotes_every_recurring_cause(tmp_path):
    root = repo_with_directives(tmp_path)
    report = report_for((("refused", 5), ("process_died", 4), ("stalled", 3)))
    seams, calls = dogfood_seams((open_item(9, 'the "stalled" cause is already open'),))
    state = {}
    actions = daily_report_dogfood._dogfood(
        root, report, SimpleNamespace(report={}), state, NOW, seams)
    assert 'filed F10: "refused" (5x in 7d)' in actions
    assert 'filed F11: "process_died" (4x in 7d)' in actions
    assert not any(a.startswith('filed') and '"stalled"' in a for a in actions)
    assert "promoted F9 -> Daily_Report_Stalled_Directive.md (Draft)" in actions
    assert set(state["promoted"]) == {"refused", "process_died", "stalled"}


def test_a_cause_a_directive_already_tracks_is_neither_filed_nor_promoted(tmp_path):
    root = repo_with_directives(tmp_path)
    (root / "docs" / "directives" / "Refused_Commands_Directive.md").write_text(
        "# Reduce refused dispatch failures\n", encoding="utf-8")
    report = report_for((("refused", 3),))
    seams, calls = dogfood_seams()
    state = {}
    actions = daily_report_dogfood._dogfood(
        root, report, SimpleNamespace(report={}), state, NOW, seams)
    assert actions == []
    assert state["promoted"] == {}
    assert not [c for c in calls if c[0] in ("add", "promote")]


def test_a_cause_already_in_the_state_file_can_be_refiled_but_not_promoted(tmp_path):
    """The state dedups promotion only; Step A's own dedup is open items/directives."""
    root = repo_with_directives(tmp_path)
    report = report_for((("refused", 3),))
    seams, calls = dogfood_seams()
    state = {"promoted": {"refused": "Daily_Report_Refused_Directive.md"}}
    actions = daily_report_dogfood._dogfood(
        root, report, SimpleNamespace(report={}), state, NOW, seams)
    assert actions == ['filed F1: "refused" (3x in 7d)']
    assert [c[0] for c in calls].count("add") == 1
    assert not [c for c in calls if c[0] == "promote"]
    assert state["promoted"] == {"refused": "Daily_Report_Refused_Directive.md"}


def test_a_filing_failure_is_named_in_step_a_and_step_b(tmp_path):
    root = repo_with_directives(tmp_path)
    report = report_for((("refused", 3),))
    seams, _ = dogfood_seams(add_error="disk full")
    actions = daily_report_dogfood._dogfood(
        root, report, SimpleNamespace(report={}), {}, NOW, seams)
    assert actions == [
        'could not file a followup for "refused": disk full',
        'promotion of "refused" refused: disk full']


def test_a_promotion_failure_is_named_and_the_cause_is_not_recorded(tmp_path):
    root = repo_with_directives(tmp_path)
    report = report_for((("refused", 3),))
    seams, _ = dogfood_seams(promote_error="directive exists")
    state = {}
    actions = daily_report_dogfood._dogfood(
        root, report, SimpleNamespace(report={}), state, NOW, seams)
    assert actions == [
        'filed F1: "refused" (3x in 7d)',
        'promotion of "refused" refused: directive exists']
    assert state["promoted"] == {}
