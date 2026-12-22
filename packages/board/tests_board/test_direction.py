"""docs/DIRECTION.md: one `yaml direction` block every agent reads, and only a
human actor may write through `answer`.

Like the roadmap writer, every write re-renders only the fenced block - keys in
FIELDS order - and leaves every other byte of the file, prose and line endings
included, exactly as it was.
"""

import json
from pathlib import Path

import pytest

from agentflow_board import direction


def direction_md(block: str, before: str = "# Direction: Demo\n\nProse stays.\n\n",
                 after: str = "\n\nTrailing prose stays too.\n") -> str:
    return f"{before}```yaml direction\n{block}```{after}"


VALID_BLOCK = """version: 1
answered: "2026-09-22 robert"
purpose: "A studio that ships small playable games."
done_when:
  - "Every published game has a way back to the arcade."
  - "A new demo can be imported and published without hand-editing lists."
do_not:
  - "Never publish a build Robert has not seen."
audience: players
hours_per_week: "1-3"
stakes: medium
"""

EMPTY_BLOCK = """version: 1
answered: ""
purpose: ""
done_when: []
do_not: []
audience: ""
hours_per_week: ""
stakes: ""
"""


def write(tmp_path, text: str, name: str = "Demo"):
    root = tmp_path / name
    docs = root / "docs"
    docs.mkdir(parents=True)
    path = docs / "DIRECTION.md"
    path.write_bytes(text.encode("utf-8"))   # bytes: write_text() turns \n into \r\n here
    return root, path


def test_a_valid_file_parses(tmp_path):
    root, path = write(tmp_path, direction_md(VALID_BLOCK))
    d = direction.load(root)
    assert d is not None and d.path == path and d.errors == []
    assert d.version == 1 and d.answered == "2026-09-22 robert"
    assert d.purpose == "A studio that ships small playable games."
    assert d.done_when == ["Every published game has a way back to the arcade.",
                           "A new demo can be imported and published without hand-editing lists."]
    assert d.do_not == ["Never publish a build Robert has not seen."]
    assert d.audience == "players" and d.hours_per_week == "1-3" and d.stakes == "medium"


def test_a_missing_file_is_none(tmp_path):
    assert direction.load(tmp_path) is None


def test_a_prose_only_file_is_zero_answers_not_an_error(tmp_path):
    """Every repo starts with prose (or nothing); the interview must be able to
    begin, so `load` reads it as all-unanswered. `validate` still reports the
    missing block - that is the linter's view of the same file."""
    root, _ = write(tmp_path, "# Direction: Demo\n\nOnly prose, no block.\n")
    d = direction.load(root)
    assert d is not None and d.errors == []
    assert direction.unanswered(d) == list(direction.QUESTIONS)
    assert direction.validate("# Direction\n\nOnly prose.\n") == [
        "no `yaml direction` fenced block"]


def test_two_blocks_are_an_error(tmp_path):
    text = VALID_BLOCK + "```\nsome prose\n```yaml direction\nversion: 1\n"
    root, _ = write(tmp_path, direction_md(text))
    assert "2 `yaml direction` blocks" in direction.load(root).errors[0]


def test_validate_reports_each_rule():
    five_done_when = """version: 1
done_when:
  - a
  - b
  - c
  - d
  - e
"""
    cases = [
        ("version: 2\npurpose: x\n", "version must be 1"),
        ("answered: \"\"\npurpose: x\n", "version must be 1"),   # version missing
        (VALID_BLOCK.replace("audience: players", "audience: everyone"),
         "audience must be one of me, players, clients, work, nobody-yet"),
        (VALID_BLOCK.replace('hours_per_week: "1-3"', "hours_per_week: lots"),
         "hours_per_week must be one of 0, <1, 1-3, 3+"),
        (VALID_BLOCK.replace("stakes: medium", "stakes: extreme"),
         "stakes must be one of low, medium, high"),
        (five_done_when, "done_when has 5 items - at most 4"),
        ("version: 1\ndo_not: nope\n", "do_not must be a list of strings"),
        ("version: 1\nbogus_key: x\n", "unknown key 'bogus_key'"),
    ]
    for block, needle in cases:
        errors = direction.validate(direction_md(block))
        assert any(needle in e for e in errors), (needle, errors)


def test_validate_passes_the_valid_block():
    assert direction.validate(direction_md(VALID_BLOCK)) == []
    assert direction.validate(direction_md(EMPTY_BLOCK)) == []


def test_an_unquoted_zero_hours_is_the_string_0(tmp_path):
    """`hours_per_week: 0` unquoted parses as int - it still means "0"."""
    root, _ = write(tmp_path, direction_md(EMPTY_BLOCK.replace(
        'hours_per_week: ""', "hours_per_week: 0")))
    d = direction.load(root)
    assert d.errors == [] and d.hours_per_week == "0"


def test_an_unknown_version_loads_empty_with_an_error(tmp_path):
    """Fail closed: a reader that does not know the version reports it and
    trusts no field in the block."""
    block = VALID_BLOCK.replace("version: 1", "version: 2")
    root, _ = write(tmp_path, direction_md(block))
    d = direction.load(root)
    assert d is not None and any("version" in e for e in d.errors)
    assert d.purpose == "" and d.done_when == [] and d.audience == ""


def test_next_question_walks_the_spec_order():
    assert direction.next_question(None) == (
        "purpose", direction.QUESTIONS["purpose"][0], ())
    d = direction.Direction()
    key, prompt, options = direction.next_question(d)
    assert key == "purpose" and prompt == direction.QUESTIONS["purpose"][0]
    d.purpose = "x"
    assert direction.next_question(d)[0] == "done_when"
    d.done_when = ["done"]
    assert direction.next_question(d)[0] == "do_not"
    d.do_not = ["never"]
    assert direction.next_question(d)[0] == "audience"
    d.audience = "me"
    assert direction.next_question(d)[0] == "hours_per_week"
    d.hours_per_week = "0"
    key, prompt, options = direction.next_question(d)
    assert key == "stakes" and options == direction.STAKES
    d.stakes = "low"
    assert direction.next_question(d) is None


def test_answer_writes_one_field_and_stamps_who_and_today(tmp_path):
    root, path = write(tmp_path, direction_md(EMPTY_BLOCK))
    out = direction.answer(path, "purpose", "A demo repo.", who="robert-claude",
                           today="2026-09-22")
    assert out == "purpose: answered (2026-09-22 robert-claude)"
    d = direction.load(root)
    assert d.purpose == "A demo repo." and d.answered == "2026-09-22 robert-claude"
    assert direction.unanswered(d) == ["done_when", "do_not", "audience",
                                       "hours_per_week", "stakes"]


def test_answer_refuses_a_non_human_actor(tmp_path):
    root, path = write(tmp_path, direction_md(EMPTY_BLOCK))
    before = path.read_bytes()
    with pytest.raises(PermissionError):
        direction.answer(path, "purpose", "invented", who="agentflow-tick",
                         today="2026-09-22")
    with pytest.raises(PermissionError):
        direction.answer(path, "purpose", "invented", who="devin-overseer",
                         today="2026-09-22")
    assert path.read_bytes() == before          # nothing was written


def test_answer_refusals_leave_the_file_untouched(tmp_path):
    root, path = write(tmp_path, direction_md(EMPTY_BLOCK))
    before = path.read_bytes()
    assert "no direction question" in direction.answer(
        path, "bogus", "x", who="robert-claude", today="2026-09-22")
    assert "audience must be one of" in direction.answer(
        path, "audience", "everyone", who="robert-claude", today="2026-09-22")
    assert "at most 4" in direction.answer(
        path, "do_not", "a; b; c; d; e", who="robert-claude", today="2026-09-22")
    assert path.read_bytes() == before


def test_answer_refuses_a_block_with_an_unknown_version(tmp_path):
    root, path = write(tmp_path, direction_md(VALID_BLOCK.replace("version: 1",
                                                                "version: 2")))
    before = path.read_bytes()
    out = direction.answer(path, "purpose", "x", who="robert-claude",
                           today="2026-09-22")
    assert "version" in out and path.read_bytes() == before


def test_a_list_answer_splits_on_semicolons_and_a_skip_marker_clears(tmp_path):
    root, path = write(tmp_path, direction_md(EMPTY_BLOCK))
    direction.answer(path, "do_not", "never a; never b", who="robert-claude",
                     today="2026-09-22")
    assert direction.load(root).do_not == ["never a", "never b"]
    direction.answer(path, "do_not", "none", who="robert-claude",
                     today="2026-09-22")
    assert direction.load(root).do_not == []


def test_answer_creates_docs_direction_md_when_missing(tmp_path):
    root = tmp_path / "Fresh"
    root.mkdir()
    out = direction.answer(root / "docs" / "DIRECTION.md", "purpose",
                           "A new repo.", who="robert-claude", today="2026-09-22")
    assert out.startswith("purpose: answered")
    text = (root / "docs" / "DIRECTION.md").read_text(encoding="utf-8")
    assert text.startswith("# Direction: Fresh") and "```yaml direction" in text
    d = direction.load(root)
    assert d.errors == [] and d.purpose == "A new repo." and d.version == 1


def test_answer_appends_the_block_to_a_prose_only_file(tmp_path):
    prose = "# Direction: Demo\n\nOld prose format.\n\n## Do not\n\n- nothing yet\n"
    root, path = write(tmp_path, prose)
    direction.answer(path, "stakes", "low", who="robert-claude", today="2026-09-22")
    text = path.read_text(encoding="utf-8")
    assert text.startswith(prose) and "```yaml direction" in text
    assert direction.load(root).stakes == "low"


def test_writes_re_render_only_the_block_and_keep_crlf(tmp_path):
    before_prose = "# Direction: Demo\r\n\r\nProse with CRLF.\r\n\r\n"
    after_prose = "\r\n\r\nTrailing prose.\r\n"
    text = before_prose + "```yaml direction\r\n" + \
        EMPTY_BLOCK.replace("\n", "\r\n") + "```" + after_prose
    root, path = write(tmp_path, text)
    direction.answer(path, "audience", "clients", who="robert-claude",
                     today="2026-09-22")
    out = path.read_bytes().decode("utf-8")
    assert out.startswith(before_prose + "```yaml direction\r\n")
    assert out.endswith("```" + after_prose)
    assert "\r\n" in out                      # line endings preserved
    assert direction.load(root).audience == "clients"


def test_render_marks_unanswered_fields(tmp_path):
    root, _ = write(tmp_path, direction_md(VALID_BLOCK.replace(
        "stakes: medium\n", "")))
    text = direction.render(direction.load(root))
    assert "purpose: A studio that ships small playable games." in text
    assert "stakes: (unanswered)" in text
    assert "unanswered: stakes" in text
    root2, _ = write(tmp_path, direction_md(VALID_BLOCK), name="Full")
    assert "none - all six answered" in direction.render(direction.load(root2))


def test_json_schema_mirror_matches_fields():
    """docs/direction.schema.json is generated from FIELDS; this fails the day
    the module and the mirror disagree."""
    schema_path = Path(__file__).resolve().parents[3] / "docs" / "direction.schema.json"
    assert json.loads(schema_path.read_text(encoding="utf-8")) == direction.json_schema()


def test_the_mirror_covers_every_field_and_no_more():
    schema = direction.json_schema()
    assert list(schema["properties"]) == list(direction.FIELDS)
    assert schema["required"] == ["version"]
    assert schema["additionalProperties"] is False
    assert schema["properties"]["version"] == {"type": "integer", "const": 1}
    assert schema["properties"]["done_when"]["maxItems"] == 4
    assert schema["properties"]["hours_per_week"]["enum"] == ["", "0", "<1", "1-3", "3+"]


# --- child projects: load(root, child_id) applies spec C3/C4 ------------------

CHILD_BLOCK = """version: 1
answered: "2026-10-01 robert"
purpose: "A shoal demo."
stakes: high
"""


def write_children_index(root, child: str = "bravo", path: str = "games/bravo",
                         docs_path: str | None = None) -> str:
    """docs/children.json with one entry; returns the child's docs dir, relative."""
    entry = {"id": child, "path": path, "label": "Bravo"}
    if docs_path:
        entry["docs_path"] = docs_path
    docs = root / "docs"
    docs.mkdir(parents=True, exist_ok=True)
    (docs / "children.json").write_text(json.dumps([entry]), encoding="utf-8")
    return docs_path or path


def write_child_direction(root, rel: str, text: str) -> Path:
    path = root / rel / "DIRECTION.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


def test_a_child_answer_overrides_and_an_unanswered_field_inherits(tmp_path):
    """C3: the child's own DIRECTION.md wins where it answers; every field it
    leaves empty comes from the parent and is named in `inherited`."""
    root, _ = write(tmp_path, direction_md(VALID_BLOCK))
    rel = write_children_index(root)
    write_child_direction(root, rel, direction_md(CHILD_BLOCK))
    d = direction.load(root, "bravo")
    assert d is not None and d.errors == []
    assert d.purpose == "A shoal demo."                     # the child's answer wins
    assert d.answered == "2026-10-01 robert"
    assert d.done_when == ["Every published game has a way back to the arcade.",
                           "A new demo can be imported and published without hand-editing lists."]
    assert d.inherited == {"done_when", "do_not", "audience", "hours_per_week"}
    assert "purpose" not in d.inherited and "stakes" not in d.inherited


def test_the_caps_tighten_down_never_up(tmp_path):
    """C4: effective hours_per_week is the smaller of parent and child,
    effective stakes the stricter - a demo can never be looser than its studio."""
    block = VALID_BLOCK.replace('hours_per_week: "1-3"', 'hours_per_week: "<1"') \
                       .replace("stakes: medium", "stakes: high")
    root, _ = write(tmp_path, direction_md(block))
    rel = write_children_index(root)
    child = CHILD_BLOCK.replace("stakes: high", 'stakes: low\nhours_per_week: "3+"')
    write_child_direction(root, rel, direction_md(child))
    d = direction.load(root, "bravo")
    assert d.hours_per_week == "<1" and d.stakes == "high"
    assert d.tightened == {"hours_per_week", "stakes"}
    assert d.inherited == {"done_when", "do_not", "audience"}


def test_a_stricter_child_cap_stands(tmp_path):
    """Tightening is one-directional: a child may be stricter than its parent,
    and then its own answer is the effective one - nothing is marked."""
    root, _ = write(tmp_path, direction_md(VALID_BLOCK))        # 1-3 / medium
    rel = write_children_index(root)
    write_child_direction(root, rel, direction_md(CHILD_BLOCK))  # stakes high
    d = direction.load(root, "bravo")
    assert d.stakes == "high" and "stakes" not in d.tightened
    assert d.hours_per_week == "1-3" and "hours_per_week" in d.inherited


def test_a_missing_child_file_falls_back_to_the_parent(tmp_path):
    """A declared child with no DIRECTION.md is the parent's direction with
    every question key marked inherited."""
    root, path = write(tmp_path, direction_md(VALID_BLOCK))
    write_children_index(root)
    d = direction.load(root, "bravo")
    assert d is not None and d.path == path
    assert d.inherited == set(direction.QUESTIONS)
    assert d.purpose.startswith("A studio")


def test_a_child_with_no_files_anywhere_is_none(tmp_path):
    root = tmp_path / "Demo"
    (root / "docs").mkdir(parents=True)
    write_children_index(root)
    assert direction.load(root, "bravo") is None


def test_a_malformed_child_file_returns_its_errors(tmp_path):
    root, _ = write(tmp_path, direction_md(VALID_BLOCK))
    rel = write_children_index(root)
    write_child_direction(root, rel, direction_md(CHILD_BLOCK.replace(
        "version: 1", "version: 9")))
    d = direction.load(root, "bravo")
    assert d is not None and any("version" in e for e in d.errors)


def test_an_unknown_child_id_raises_keyerror(tmp_path):
    root, _ = write(tmp_path, direction_md(VALID_BLOCK))
    write_children_index(root)
    with pytest.raises(KeyError):
        direction.load(root, "nope")


def test_docs_path_points_the_child_elsewhere(tmp_path):
    """`docs_path` in children.json wins over `path` for where the child's
    documents live."""
    root, _ = write(tmp_path, direction_md(VALID_BLOCK))
    write_children_index(root, docs_path="docs/demos/bravo")
    write_child_direction(root, "docs/demos/bravo", direction_md(CHILD_BLOCK))
    d = direction.load(root, "bravo")
    assert d.purpose == "A shoal demo."


def test_render_marks_inherited_and_tightened_fields(tmp_path):
    block = VALID_BLOCK.replace('hours_per_week: "1-3"', 'hours_per_week: "<1"')
    root, _ = write(tmp_path, direction_md(block))
    rel = write_children_index(root)
    child = CHILD_BLOCK.replace("stakes: high", 'hours_per_week: "3+"')
    write_child_direction(root, rel, direction_md(child))
    text = direction.render(direction.load(root, "bravo"))
    assert "purpose: A shoal demo." in text
    assert "audience: players (inherited from Demo)" in text
    assert "done_when: (inherited from Demo)" in text
    assert "hours_per_week: <1 (tightened by Demo)" in text


def test_next_question_offers_an_inherited_empty_field(tmp_path):
    """A field unanswered in both files is inherited-empty on the merged
    direction - `next_question` still offers it, in spec order."""
    block = VALID_BLOCK.replace("audience: players\n", "")
    root, _ = write(tmp_path, direction_md(block))
    rel = write_children_index(root)
    write_child_direction(root, rel, direction_md(CHILD_BLOCK))
    d = direction.load(root, "bravo")
    assert "audience" in d.inherited and d.audience == ""
    assert direction.next_question(d)[0] == "audience"
