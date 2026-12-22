"""docs/ROADMAP.md: one `yaml roadmap` block the swarm reads and Robert approves once.

Every writer must leave the rest of the file - prose, comments, line endings -
byte-for-byte identical; only the fenced block is re-rendered.
"""

import json

import pytest
import yaml

from agentflow_board import roadmap


def roadmap_md(block: str, before: str = "# Roadmap: Demo\n\nWhy these milestones.\n\n",
               after: str = "\n\nTrailing prose stays too.\n") -> str:
    return f"{before}```yaml roadmap\n{block}```{after}"


VALID_BLOCK = """status: draft
approved: ""
milestones:
  - id: M1
    title: Games link back to the arcade
    status: active
    exit:
      - test: "cd ts && npx vitest run"
      - file: "ts/src/ui/GameShell.tsx"
      - grep: {path: "data/arcade.json", pattern: "exit"}
    steps:
      - id: M1.1
        title: Adopt GameShell
        kind: refactor
        status: pending
        directive: ""
        detail: One paragraph on why.
  - id: M2
    title: Next thing
    status: pending
    exit: []
    steps:
      - id: M2.1
        title: Later
        kind: docs
        status: pending
        directive: ""
        detail: ""
"""


def write(tmp_path, text: str, name: str = "Demo"):
    root = tmp_path / name
    docs = root / "docs"
    docs.mkdir(parents=True)
    path = docs / "ROADMAP.md"
    path.write_bytes(text.encode("utf-8"))   # bytes: write_text() turns \n into \r\n here
    return root, path


def test_a_valid_file_parses(tmp_path):
    root, path = write(tmp_path, roadmap_md(VALID_BLOCK))
    rm = roadmap.load(root)
    assert rm is not None and rm.path == path and rm.errors == []
    assert rm.status == "draft" and rm.approved == ""
    assert [m.id for m in rm.milestones] == ["M1", "M2"]
    m1 = rm.milestones[0]
    assert m1.title == "Games link back to the arcade" and m1.status == "active"
    assert m1.exit == [{"test": "cd ts && npx vitest run"},
                       {"file": "ts/src/ui/GameShell.tsx"},
                       {"grep": {"path": "data/arcade.json", "pattern": "exit"}}]
    step = m1.steps[0]
    assert (step.id, step.kind, step.status, step.directive) == ("M1.1", "refactor", "pending", "")
    assert "GameShell" in step.title and "paragraph" in step.detail


def test_a_missing_file_is_none(tmp_path):
    assert roadmap.load(tmp_path) is None


def test_bad_yaml_gives_errors_not_a_raise(tmp_path):
    root, _ = write(tmp_path, roadmap_md("status: [unclosed\n  - x\n"))
    rm = roadmap.load(root)
    assert rm is not None and rm.errors and "YAML" in rm.errors[0]


def test_no_block_and_two_blocks_are_schema_errors(tmp_path):
    root, _ = write(tmp_path, "# Roadmap\n\nOnly prose, no block.\n")
    assert roadmap.load(root).errors == ["no `yaml roadmap` fenced block"]
    two = VALID_BLOCK + "```\nsome prose\n```yaml roadmap\nstatus: draft\n"
    root2, _ = write(tmp_path, roadmap_md(two), name="Two")
    assert "2 `yaml roadmap` blocks" in roadmap.load(root2).errors[0]


def test_validate_reports_each_rule():
    cases = [
        ("status: bogus\napproved: ''\nmilestones: []\n", "status must be one of"),
        ("status: draft\napproved: ''\nmilestones: x\n", "milestones must be a list"),
        (VALID_BLOCK.replace("status: active\n    exit", "status: weird\n    exit"),
         "status must be one of pending, active, done, blocked"),
        (VALID_BLOCK.replace("kind: refactor", "kind: magic"),
         "kind must be one of tests, docs, refactor, fix, feature, design"),
        (VALID_BLOCK.replace("status: pending\n        directive", "status: skipped\n        directive"),
         "status must be one of pending, queued, done"),
        (VALID_BLOCK.replace("id: M2\n    title", "id: M1\n    title"), "duplicate milestone id"),
        (VALID_BLOCK.replace("id: M2.1", "id: M1.1"), "duplicate step id"),
        (VALID_BLOCK.replace("status: pending\n    exit: []", "status: active\n    exit: []"),
         "2 milestones are active"),
        (VALID_BLOCK.replace("- file:", "- shell:"), "exactly one of test, file, grep"),
        (VALID_BLOCK.replace('- grep: {path: "data/arcade.json", pattern: "exit"}',
                            '- grep: {path: "data/arcade.json"}'), "grep exit needs path and pattern"),
        (VALID_BLOCK.replace("  - id: M2\n    title: Next thing", "  - title: Next thing"), "no id"),
        (VALID_BLOCK.replace("      - id: M2.1\n        title: Later", "      - title: Later"), "no id"),
    ]
    for block, needle in cases:
        errors = roadmap.validate(roadmap_md(block))
        assert any(needle in e for e in errors), (needle, errors)


def test_validate_passes_the_valid_block():
    assert roadmap.validate(roadmap_md(VALID_BLOCK)) == []


def test_approve_stamps_and_flips_status(tmp_path):
    root, path = write(tmp_path, roadmap_md(VALID_BLOCK))
    msg = roadmap.approve(path, who="robert-claude", today="2026-09-22")
    assert msg == "roadmap approved (2026-09-22 robert-claude)"
    rm = roadmap.load(root)
    assert rm.status == "approved" and rm.approved == "2026-09-22 robert-claude"


def test_approve_refuses_an_invalid_roadmap(tmp_path):
    bad = VALID_BLOCK.replace("status: active\n    exit", "status: bogus\n    exit")
    _, path = write(tmp_path, roadmap_md(bad))
    before = path.read_text(encoding="utf-8")
    msg = roadmap.approve(path, who="robert-claude", today="2026-09-22")
    assert msg.startswith("not approved:") and "status" in msg
    assert path.read_text(encoding="utf-8") == before          # refused: file untouched


def test_approve_preserves_prose_and_crlf(tmp_path):
    text = roadmap_md(VALID_BLOCK).replace("\n", "\r\n")
    _, path = write(tmp_path, text)
    roadmap.approve(path, who="robert", today="2026-09-22")
    raw = path.read_bytes()
    assert b"# Roadmap: Demo\r\n" in raw and b"Trailing prose stays too.\r\n" in raw
    assert b"\n" not in raw.replace(b"\r\n", b"")              # no bare LF anywhere
    assert raw.count(b"```") == 2 and b"status: approved" in raw


def test_set_step_and_set_milestone_round_trip(tmp_path):
    root, path = write(tmp_path, roadmap_md(VALID_BLOCK))
    assert roadmap.set_step(path, "M1.1", "queued", directive="Shell_Directive.md").startswith("M1.1")
    rm = roadmap.load(root)
    step = rm.milestones[0].steps[0]
    assert step.status == "queued" and step.directive == "Shell_Directive.md"
    assert roadmap.set_milestone(path, "M2", "blocked").startswith("M2")
    assert roadmap.load(root).milestones[1].status == "blocked"


def test_setters_refuse_unknown_ids_and_statuses(tmp_path):
    _, path = write(tmp_path, roadmap_md(VALID_BLOCK))
    before = path.read_text(encoding="utf-8")
    assert "no step" in roadmap.set_step(path, "M9.9", "done")
    assert "unknown step status" in roadmap.set_step(path, "M1.1", "bogus")
    assert "no milestone" in roadmap.set_milestone(path, "M9", "done")
    assert "unknown milestone status" in roadmap.set_milestone(path, "M1", "bogus")
    assert path.read_text(encoding="utf-8") == before          # a refusal writes nothing


def test_the_block_renders_keys_in_spec_order(tmp_path):
    scrambled = """milestones:
  - steps:
      - detail: d
        directive: ""
        status: pending
        kind: fix
        title: t
        id: S1
    exit: []
    status: pending
    title: m
    id: M1
approved: ""
status: draft
"""
    _, path = write(tmp_path, roadmap_md(scrambled))
    roadmap.set_step(path, "S1", "done")
    block = path.read_text(encoding="utf-8").split("```yaml roadmap\n")[1].split("```")[0]
    keys = [line.split(":")[0] for line in block.splitlines() if line and line[0].isalnum()]
    assert keys == ["status", "approved", "milestones"]
    data = yaml.safe_load(block)
    m = data["milestones"][0]
    assert list(m) == ["id", "title", "status", "exit", "steps"]
    assert list(m["steps"][0]) == ["id", "title", "kind", "status", "directive", "detail"]


# --- depth keys: reviewed/replan/stop/revive, step size/value/needs/accept ------

RICH_BLOCK = """status: draft
approved: ""
reviewed: "2026-09-20"
replan_after_days: 7
stop_if: "Park it if the arcade ships without the shell."
revive_if: "A new game needs the shell."
milestones:
  - id: M1
    title: Games link back to the arcade
    status: active
    exit:
      - test: "uv run pytest -q"
    steps:
      - id: M1.1
        title: Adopt GameShell
        kind: refactor
        size: M
        value: 4
        needs: ["M1.2"]
        status: pending
        directive: ""
        detail: One paragraph on why.
        accept:
          - test: "uv run pytest -q"
          - file: "ts/src/ui/GameShell.tsx"
      - id: M1.2
        title: Write the shell
        kind: feature
        size: S
        value: 5
        status: pending
        directive: ""
        detail: ""
"""


def test_the_new_top_level_and_step_keys_parse(tmp_path):
    root, _ = write(tmp_path, roadmap_md(RICH_BLOCK))
    rm = roadmap.load(root)
    assert rm.errors == []
    assert rm.reviewed == "2026-09-20" and rm.replan_after_days == 7
    assert rm.stop_if.startswith("Park it") and rm.revive_if.startswith("A new game")
    s1, s2 = rm.milestones[0].steps
    assert (s1.size, s1.value, s1.needs) == ("M", 4, ["M1.2"])
    assert s1.accept == [{"test": "uv run pytest -q"}, {"file": "ts/src/ui/GameShell.tsx"}]
    assert (s2.size, s2.value, s2.needs, s2.accept) == ("S", 5, [], [])


def test_the_new_keys_are_optional(tmp_path):
    root, _ = write(tmp_path, roadmap_md(VALID_BLOCK))
    rm = roadmap.load(root)
    assert rm.errors == []                          # the old format still validates
    assert rm.reviewed == "" and rm.replan_after_days == 14 and rm.stop_if == ""
    step = rm.milestones[0].steps[0]
    assert step.size == "" and step.value is None and step.needs == [] and step.accept == []


def test_validate_reports_bad_size_and_value():
    cases = [
        ("size: XL", "size must be one of S, M, L"),
        ("size: medium", "size must be one of S, M, L"),
        ("value: 0", "value must be"),
        ("value: 6", "value must be"),
        ("value: high", "value must be"),
        ("needs: M1.1", "needs must be a list"),
        ("accept: {}", "accept must be a list"),
        ('accept:\n          - shell: "ls"', "exactly one of test, file, grep"),
    ]
    for bad, needle in cases:
        block = VALID_BLOCK.replace("kind: refactor", f"kind: refactor\n        {bad}")
        errors = roadmap.validate(roadmap_md(block))
        assert any(needle in e for e in errors), (bad, errors)


def test_validate_reports_unknown_needs_ids_and_cycles():
    block = VALID_BLOCK.replace("kind: refactor", 'kind: refactor\n        needs: ["M9.9"]')
    errors = roadmap.validate(roadmap_md(block))
    assert any("needs" in e and "M9.9" in e for e in errors), errors
    # a 2-step cycle, across milestones: each needs the other
    cycle = (VALID_BLOCK
             .replace("kind: refactor", 'kind: refactor\n        needs: ["M2.1"]')
             .replace("kind: docs", 'kind: docs\n        needs: ["M1.1"]'))
    errors = roadmap.validate(roadmap_md(cycle))
    assert any("cycle" in e for e in errors), errors


def test_needs_may_cross_milestones_inside_one_roadmap(tmp_path):
    block = VALID_BLOCK.replace("kind: refactor", 'kind: refactor\n        needs: ["M2.1"]')
    assert roadmap.validate(roadmap_md(block)) == []


def test_new_keys_render_in_spec_order(tmp_path):
    scrambled = """revive_if: r
stop_if: s
replan_after_days: 21
reviewed: "2026-09-21"
milestones:
  - steps:
      - accept:
          - file: f.py
        detail: d
        directive: ""
        status: pending
        needs: [N1]
        value: 2
        size: S
        kind: fix
        title: t
        id: S1
      - id: N1
        title: n
        kind: fix
        status: done
    exit: []
    status: active
    title: m
    id: M1
approved: ""
status: draft
"""
    _, path = write(tmp_path, roadmap_md(scrambled))
    roadmap.set_step(path, "S1", "queued")
    block = path.read_text(encoding="utf-8").split("```yaml roadmap\n")[1].split("```")[0]
    data = yaml.safe_load(block)
    assert list(data) == ["status", "approved", "reviewed", "replan_after_days",
                          "stop_if", "revive_if", "milestones"]
    step = data["milestones"][0]["steps"][0]
    assert list(step) == ["id", "title", "kind", "size", "value", "needs",
                          "status", "directive", "detail", "accept"]


def test_an_old_format_block_gains_no_new_keys_on_rewrite(tmp_path):
    _, path = write(tmp_path, roadmap_md(VALID_BLOCK))
    roadmap.set_step(path, "M1.1", "queued")
    block = path.read_text(encoding="utf-8").split("```yaml roadmap\n")[1].split("```")[0]
    for key in ("reviewed", "replan_after_days", "stop_if", "revive_if",
                "size", "value", "needs", "accept"):
        assert f"{key}:" not in block


def test_next_steps_returns_ready_pending_steps_value_first(tmp_path):
    block = """status: approved
approved: "2026-09-22 robert"
milestones:
  - id: M1
    title: Active
    status: active
    exit: []
    steps:
      - id: M1.1
        title: low
        kind: fix
        value: 2
        status: pending
      - id: M1.2
        title: high
        kind: fix
        value: 5
        status: pending
      - id: M1.3
        title: mid first
        kind: fix
        value: 3
        status: pending
      - id: M1.4
        title: mid second
        kind: fix
        value: 3
        status: pending
      - id: M1.5
        title: blocked on a queued step
        kind: fix
        value: 5
        needs: ["M1.6"]
        status: pending
      - id: M1.6
        title: queued, not pending
        kind: fix
        status: queued
      - id: M1.7
        title: already done
        kind: fix
        status: done
      - id: M1.8
        title: ready because its need is done
        kind: fix
        value: 1
        needs: ["M1.7"]
        status: pending
  - id: M2
    title: Pending milestone - its steps never count
    status: pending
    exit: []
    steps:
      - id: M2.1
        title: waits its turn
        kind: fix
        value: 5
        status: pending
"""
    root, _ = write(tmp_path, roadmap_md(block))
    ready = roadmap.next_steps(roadmap.load(root))
    assert [s.id for s in ready] == ["M1.2", "M1.3", "M1.4", "M1.1", "M1.8"]


def test_next_steps_is_empty_without_an_active_milestone(tmp_path):
    block = VALID_BLOCK.replace("status: active", "status: pending")
    root, _ = write(tmp_path, roadmap_md(block))
    assert roadmap.next_steps(roadmap.load(root)) == []


def test_stale_flags_missing_and_old_reviews(tmp_path):
    from datetime import date
    today = date(2026, 9, 22)
    # reviewed 2026-09-20 with replan_after_days 7: fresh
    root, _ = write(tmp_path, roadmap_md(RICH_BLOCK), name="Fresh")
    assert roadmap.stale(roadmap.load(root), today) is False
    # reviewed 2026-09-15 is exactly 7 days back - not "older than" yet
    edge = RICH_BLOCK.replace('reviewed: "2026-09-20"', 'reviewed: "2026-09-15"')
    root, _ = write(tmp_path, roadmap_md(edge), name="Edge")
    assert roadmap.stale(roadmap.load(root), today) is False
    # 2026-09-14 is older than 7 days: stale
    old = RICH_BLOCK.replace('reviewed: "2026-09-20"', 'reviewed: "2026-09-14"')
    root, _ = write(tmp_path, roadmap_md(old), name="Old")
    assert roadmap.stale(roadmap.load(root), today) is True
    # no reviewed key at all: stale, and replan defaults to 14 days
    root, _ = write(tmp_path, roadmap_md(VALID_BLOCK), name="Missing")
    assert roadmap.stale(roadmap.load(root), today) is True
    default = VALID_BLOCK.replace("approved: \"\"\n", 'approved: ""\nreviewed: "2026-09-01"\n')
    root, _ = write(tmp_path, roadmap_md(default), name="Default")
    assert roadmap.stale(roadmap.load(root), today) is True   # 21 days > default 14


# --------------------------------------------------------------- questions

def test_questions_parse_and_open_questions_filters_answered(tmp_path):
    block = VALID_BLOCK + """questions:
  - id: q-1
    status: open
    asked: "2026-09-22"
    asked_by: robert-claude
    prompt: Is the migration complete?
    options: ["Yes", "No", "In progress"]
  - id: q-2
    status: answered
    asked: "2026-09-20"
    asked_by: robert-claude
    prompt: Old, already answered
    answer: Yes
    answered: "2026-09-21"
"""
    root, path = write(tmp_path, roadmap_md(block))
    rm = roadmap.load(root)
    assert rm.errors == []
    assert [q.id for q in rm.questions] == ["q-1", "q-2"]
    q1 = rm.questions[0]
    assert q1.status == "open" and q1.options == ["Yes", "No", "In progress"]
    assert [q.id for q in roadmap.open_questions(rm)] == ["q-1"]


def test_question_validation_catches_bad_status_missing_prompt_and_duplicates(tmp_path):
    block = VALID_BLOCK + """questions:
  - id: q-1
    status: bogus
    prompt: ""
  - id: q-1
    status: open
    prompt: Duplicate id
"""
    root, _ = write(tmp_path, roadmap_md(block))
    rm = roadmap.load(root)
    joined = "; ".join(rm.errors)
    assert "status must be one of" in joined
    assert "prompt must be a non-empty string" in joined
    assert "duplicate question id" in joined


def test_answered_question_without_an_answer_is_invalid(tmp_path):
    block = VALID_BLOCK + """questions:
  - id: q-1
    status: answered
    prompt: Missing its answer
"""
    root, _ = write(tmp_path, roadmap_md(block))
    assert any("answer is empty" in e for e in roadmap.load(root).errors)


def test_ask_question_then_answer_question_round_trip(tmp_path):
    root, path = write(tmp_path, roadmap_md(VALID_BLOCK))
    msg = roadmap.ask_question(
        path, "firebase-migration-status",
        "What's the current state of the Firebase project migration?",
        options=["Complete", "In progress", "Not started"],
        asked_by="robert-claude", today="2026-09-22")
    assert msg == "firebase-migration-status: asked"
    rm = roadmap.load(root)
    assert rm.errors == []
    q = rm.questions[0]
    assert q.status == "open" and q.asked == "2026-09-22" and q.asked_by == "robert-claude"
    assert q.options == ["Complete", "In progress", "Not started"]

    msg = roadmap.answer_question(path, "firebase-migration-status", "In progress",
                                   today="2026-09-23")
    assert msg == "firebase-migration-status: answered"
    rm = roadmap.load(root)
    q = rm.questions[0]
    assert q.status == "answered" and q.answer == "In progress" and q.answered == "2026-09-23"
    assert roadmap.open_questions(rm) == []


def test_ask_question_refuses_duplicate_id_and_bad_options(tmp_path):
    root, path = write(tmp_path, roadmap_md(VALID_BLOCK))
    roadmap.ask_question(path, "q-1", "First question?", today="2026-09-22")
    msg = roadmap.ask_question(path, "q-1", "Second question, same id?", today="2026-09-22")
    assert "already exists" in msg
    msg = roadmap.ask_question(path, "q-2", "Bad options", options=["ok", ""], today="2026-09-22")
    assert "options must be" in msg


def test_answer_question_refuses_unknown_id_and_empty_answer(tmp_path):
    root, path = write(tmp_path, roadmap_md(VALID_BLOCK))
    roadmap.ask_question(path, "q-1", "A question?", today="2026-09-22")
    assert roadmap.answer_question(path, "no-such-id", "Yes") == "no question 'no-such-id'"
    assert roadmap.answer_question(path, "q-1", "") == "answer must be non-empty"


def test_questions_preserve_prose_and_round_trip_through_old_format_files(tmp_path):
    # A roadmap with no questions key at all still parses and re-renders unchanged.
    root, path = write(tmp_path, roadmap_md(VALID_BLOCK))
    roadmap.set_step(path, "M1.1", "queued")
    raw = path.read_text(encoding="utf-8")
    assert "questions:" not in raw


# --- child projects: load(root, child_id) reads the child's own ROADMAP.md ----

CHILD_BLOCK = """status: approved
approved: "2026-10-01 robert"
milestones:
  - id: B1
    title: Bravo ships
    status: active
    exit: []
    steps:
      - id: B1.1
        title: First step
        kind: feature
        status: pending
        directive: ""
        detail: ""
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


def write_child_roadmap(root, rel: str, text: str):
    path = root / rel / "ROADMAP.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


def test_a_child_roadmap_loads_from_the_childs_docs_dir(tmp_path):
    """C3: a child's ROADMAP.md lives with the child - the parent's own roadmap
    is untouched by `child_id`."""
    root, _ = write(tmp_path, roadmap_md(VALID_BLOCK))
    rel = write_children_index(root)
    path = write_child_roadmap(root, rel, roadmap_md(CHILD_BLOCK))
    rm = roadmap.load(root, "bravo")
    assert rm is not None and rm.path == path and rm.errors == []
    assert rm.status == "approved" and rm.approved == "2026-10-01 robert"
    assert [m.id for m in rm.milestones] == ["B1"]
    assert roadmap.next_steps(rm)[0].id == "B1.1"


def test_docs_path_redirects_the_child_roadmap(tmp_path):
    root, _ = write(tmp_path, roadmap_md(VALID_BLOCK))
    rel = write_children_index(root, docs_path="docs/demos/bravo")
    path = write_child_roadmap(root, rel, roadmap_md(CHILD_BLOCK))
    rm = roadmap.load(root, "bravo")
    assert rm is not None and rm.path == path


def test_a_missing_child_roadmap_is_none(tmp_path):
    root, _ = write(tmp_path, roadmap_md(VALID_BLOCK))
    write_children_index(root)
    assert roadmap.load(root, "bravo") is None


def test_an_unknown_child_id_raises_keyerror(tmp_path):
    root, _ = write(tmp_path, roadmap_md(VALID_BLOCK))
    write_children_index(root)
    with pytest.raises(KeyError):
        roadmap.load(root, "nope")


def test_a_malformed_child_roadmap_returns_errors(tmp_path):
    root, _ = write(tmp_path, roadmap_md(VALID_BLOCK))
    rel = write_children_index(root)
    write_child_roadmap(root, rel, roadmap_md("status: [unclosed\n  - x\n"))
    rm = roadmap.load(root, "bravo")
    assert rm is not None and rm.errors and "YAML" in rm.errors[0]
