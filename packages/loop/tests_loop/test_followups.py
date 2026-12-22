from datetime import datetime

import pytest

from agentflow_loop import followups

NOW = datetime(2026, 9, 25, 12, 31)


def inbox(tmp_path):
    return tmp_path / "docs" / "FOLLOWUPS.md"


def test_add_to_a_missing_file_creates_the_header_and_F1(tmp_path):
    path = inbox(tmp_path)
    item = followups.add(path, "drift guard is too coarse", "claude-laptop", NOW)
    assert item.n == 1 and not item.closed
    text = path.read_text(encoding="utf-8")
    assert text.startswith("# Follow-ups")
    assert "- [ ] F1 · 2026-09-25 12:31 · claude-laptop · drift guard is too coarse" in text


def test_ids_stay_monotonic_after_a_close(tmp_path):
    path = inbox(tmp_path)
    followups.add(path, "one", "a", NOW)
    followups.add(path, "two", "a", NOW)
    followups.close(path, [1], "dropped: duplicate", NOW, actor="a")
    item = followups.add(path, "three", "a", NOW)
    assert item.n == 3                                     # F1 was not reused
    items = followups.load(path)
    assert items[0].closed and items[0].where == "dropped: duplicate"


def test_add_refuses_empty_multiline_and_overlong_text(tmp_path):
    path = inbox(tmp_path)
    for bad in ("", "   ", "two\nlines", "x" * 301):
        with pytest.raises(followups.FollowupError):
            followups.add(path, bad, "a", NOW)
    assert not path.exists()                               # nothing was written


def test_add_appends_the_source(tmp_path):
    path = inbox(tmp_path)
    item = followups.add(path, "a thing", "a", NOW, source="mail #238")
    assert item.text.endswith("(source: mail #238)")


def test_close_refuses_unknown_and_closed_ids(tmp_path):
    path = inbox(tmp_path)
    followups.add(path, "one", "a", NOW)
    with pytest.raises(followups.FollowupError, match="F9"):
        followups.close(path, [9], "X_Directive.md", NOW, actor="a")
    followups.close(path, [1], "X_Directive.md", NOW, actor="a")
    with pytest.raises(followups.FollowupError, match="already closed"):
        followups.close(path, [1], "Y_Directive.md", NOW, actor="a")


def test_load_skips_malformed_lines(tmp_path):
    path = inbox(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text("# Follow-ups\n\nnot an item\n- [ ] F4 · bogus-stamp · a · x\n"
                    "- [ ] F4 · 2026-09-25 12:31 · a · real\n", encoding="utf-8")
    [item] = followups.load(path)
    assert item.n == 4 and item.text == "real"
    assert followups.load(tmp_path / "docs" / "MISSING.md") == []


def test_promote_writes_a_draft_and_closes_the_items(tmp_path):
    path = inbox(tmp_path)
    followups.add(path, "first finding", "a", NOW)
    followups.add(path, "second finding", "a", NOW)
    followups.add(path, "unrelated", "a", NOW)
    out = tmp_path / "docs" / "directives" / "Group_Directive.md"
    out.parent.mkdir(parents=True)
    result = followups.promote(path, [1, 2], out, "Group the findings", "a", NOW)
    assert result == out
    text = out.read_text(encoding="utf-8")
    assert "| Status | Draft |" in text and "# Group the findings" in text
    assert "## Follow-ups included" in text
    assert "- [ ] F1 · 2026-09-25 12:31 · a · first finding" in text
    for heading in ("Why this exists", "Scope", "The work", "What NOT to do",
                    "Verification", "Rules for this run", "Completion criteria", "Report"):
        assert f"## {heading}" in text
    items = {i.n: i for i in followups.load(path)}
    assert items[1].closed and items[1].where == "Group_Directive.md"
    assert items[2].closed and not items[3].closed


def test_promote_refuses_an_existing_file(tmp_path):
    path = inbox(tmp_path)
    followups.add(path, "one", "a", NOW)
    out = tmp_path / "docs" / "directives" / "Group_Directive.md"
    out.parent.mkdir(parents=True)
    out.write_text("taken\n", encoding="utf-8")
    with pytest.raises(followups.FollowupError, match="already exists"):
        followups.promote(path, [1], out, "T", "a", NOW)
    assert not followups.load(path)[0].closed              # the refusal closed nothing
