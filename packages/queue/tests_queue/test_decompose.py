"""The deterministic decomposer (Directive_Decomposer): the pure partition
module, the `after <slug>` fifth checklist field, and the priority/Depends-on
contract extensions on service.create. Same seams as test_subtasks — fixture
files under a patched WORKSPACE_ROOT, never a live queue."""

from pathlib import Path

import pytest

from directive_queue_mcp import config, decompose as decomp, gates
from directive_queue_mcp import queue_block as qb, service, store, subtasks
from tests_queue.conftest import run_git


@pytest.fixture
def ws(repo, monkeypatch):
    monkeypatch.setattr(config, "WORKSPACE_ROOT", repo.parent)
    monkeypatch.setattr(config, "PROTECTED_REPOS", frozenset())
    return repo


def _write(repo: Path, name: str, state: qb.QueueState | None = None,
           body: str = "# D\n") -> Path:
    path = repo / "docs" / "directives" / name
    path.write_text(body + ("\n" + qb.render(state) + "\n" if state else ""),
                    encoding="utf-8")
    return path


def _live_parent(repo: Path, name: str = "Parent_Directive.md", body: str = "# D\n",
                 **fields) -> Path:
    return _write(repo, name, qb.QueueState("In progress", "devin", **fields), body=body)


# The fixture repo's `git ls-files` — what every rule resolves its claims
# against. A file not on this list cannot be claimed or mentioned safely.
FILES = [
    "packages/queue/a.py", "packages/queue/b.py",
    "packages/loop/c.py", "packages/loop/d.py",
    "packages/board/e.py",
    "docs/guide.md",
    *[f"tests/test_{i}.py" for i in range(1, 10)],
    "tests/test_queue_a.py", "tests/test_loop_c.py",
]


def _partition(text, files=FILES, **kw):
    marker = decomp.parse_marker(text)
    assert marker is not None, "fixture must carry a ## Decompose section"
    return decomp.partition(text, files, marker,
                            max_children=kw.get("max_children", 4),
                            max_depth=kw.get("max_depth", 2),
                            parent_depth=kw.get("parent_depth", 0))


# --- the `## Decompose` marker -----------------------------------------------------


def test_parse_marker_reads_the_key_lines():
    marker = decomp.parse_marker("# D\n\n## Decompose\n\nby: package\nmax: 3\nkind: fix\n")
    assert marker.by == "package" and marker.max == 3 and marker.kind == "fix"
    assert marker.malformed == ()


def test_parse_marker_absent_section_is_none():
    assert decomp.parse_marker("# D\n\nno marker\n") is None


def test_parse_marker_a_dash_kind_means_inherit():
    marker = decomp.parse_marker("## Decompose\n\nby: module\nkind: -\n")
    assert marker.kind is None and not marker.malformed


def test_parse_marker_ends_at_the_next_h2():
    marker = decomp.parse_marker("## Decompose\n\nby: package\n\n## Notes\n\nby: module\n")
    assert marker.by == "package" and not marker.malformed


def test_parse_marker_a_bad_rule_and_bad_max_are_malformed_never_guessed():
    marker = decomp.parse_marker("## Decompose\n\nby: vibes\nmax: two\n")
    assert marker.by is None
    assert any("by:" in r for r in marker.malformed)
    assert any("max:" in r for r in marker.malformed)


def test_parse_marker_unknown_key_and_missing_by():
    marker = decomp.parse_marker("## Decompose\n\nplease: split\n")
    assert any("unknown key" in r for r in marker.malformed)
    assert any("by: is required" in r for r in marker.malformed)


# --- by: package / by: module --------------------------------------------------------

SCOPE_TWO_PKGS = """# D

<!-- scope: packages/queue/**; packages/loop/** -->

## Decompose

by: package
"""

SCOPE_ONE_DIR = """# D

<!-- scope: packages/queue/** -->

## Decompose

by: module
"""


def test_by_package_groups_one_level_below_the_shared_prefix():
    part = _partition(SCOPE_TWO_PKGS)
    assert part.ambiguous == []
    by_title = {i.title: i for i in part.items}
    assert set(by_title) == {"packages/loop", "packages/queue"}
    assert by_title["packages/queue"].scope_globs == ("packages/queue/**",)
    assert by_title["packages/queue"].matched == \
        ("packages/queue/a.py", "packages/queue/b.py")


def test_by_package_under_the_scope_threshold_still_splits():
    part = _partition(SCOPE_TWO_PKGS)
    assert len(part.items) == 2          # two groups < PACKAGES_WARN is still fine


def test_by_package_more_groups_than_the_cap_is_ambiguous():
    five = [f"p{i}/x.py" for i in range(1, 6)]
    text = """# D

<!-- scope: p1/**; p2/**; p3/**; p4/**; p5/** -->

## Decompose

by: package
"""
    part = _partition(text, files=five, max_children=4)
    assert len(part.items) == 5
    assert any("over the spawn cap 4" in r for r in part.ambiguous)


def test_by_package_a_single_directory_groups_per_file_below_the_prefix():
    """`packages/queue/**` shares the `packages/queue` prefix; the groups one
    level below it are the files themselves."""
    part = _partition(SCOPE_ONE_DIR.replace("by: module", "by: package"))
    assert part.ambiguous == []
    assert {i.scope_globs for i in part.items} == \
        {("packages/queue/a.py",), ("packages/queue/b.py",)}


def test_by_package_a_single_group_cannot_split():
    text = "# D\n\n<!-- scope: packages/queue/a.py -->\n\n## Decompose\n\nby: package\n"
    part = _partition(text)
    assert any("nothing to split" in r for r in part.ambiguous)


def test_by_package_scope_resolving_to_nothing_is_ambiguous():
    text = "# D\n\n<!-- scope: nowhere/** -->\n\n## Decompose\n\nby: package\n"
    part = _partition(text)
    assert any("resolves to no repo files" in r for r in part.ambiguous)


def test_by_module_one_child_per_sibling_file():
    part = _partition(SCOPE_ONE_DIR)
    assert part.ambiguous == []
    assert [i.title for i in part.items] == ["a", "b"]
    assert part.items[0].scope_globs == ("packages/queue/a.py",)
    assert part.items[0].matched == ("packages/queue/a.py",)


def test_by_module_refuses_files_that_are_not_siblings():
    part = _partition(SCOPE_TWO_PKGS.replace("by: package", "by: module"))
    assert any("span" in r and "directories" in r for r in part.ambiguous)


# --- by: criteria / by: deliverable --------------------------------------------------


def test_by_criteria_groups_adjacent_runs_under_the_cap():
    text = ("# D\n\n## Decompose\n\nby: criteria\n\n"
            "## 4. Completion criteria\n\n"
            + "\n".join(f"- [ ] criterion {i} lands tests/test_{i}.py"
                        for i in range(1, 10)) + "\n")
    part = _partition(text, max_children=4)
    assert part.ambiguous == []
    assert len(part.items) == 3                 # nine criteria, chunks of three
    assert "criterion 1" in part.items[0].scope
    assert "criterion 3" in part.items[0].scope  # adjacent, not interleaved
    assert "[ ]" not in part.items[0].title      # the checkbox mark is stripped
    assert all(i.scope_globs for i in part.items)
    assert part.items[0].scope_globs[0].startswith("tests/test_")


def test_by_criteria_a_single_criterion_cannot_split():
    text = ("# D\n\n## Decompose\n\nby: criteria\n\n"
            "## Completion criteria\n\n- [ ] one thing in tests/test_1.py\n")
    part = _partition(text)
    assert any("nothing to split" in r for r in part.ambiguous)


def test_by_deliverable_one_child_per_entry():
    text = ("# D\n\n## Decompose\n\nby: deliverable\n\n"
            "## Deliverables\n\n"
            "- queue package work under packages/queue/a.py\n"
            "- loop package work under packages/loop/c.py\n")
    part = _partition(text)
    assert part.ambiguous == []
    assert len(part.items) == 2
    assert part.items[0].scope_globs == ("packages/queue/a.py",)


def test_by_deliverable_without_the_section_is_ambiguous():
    part = _partition("# D\n\n## Decompose\n\nby: deliverable\n")
    assert any("Deliverables" in r or "Phases" in r for r in part.ambiguous)


# --- ambiguity is verified, never asserted -------------------------------------------


def test_a_file_claimed_by_two_children_is_ambiguous():
    text = ("# D\n\n## Decompose\n\nby: criteria\n\n"
            "## Completion criteria\n\n"
            "- [ ] one covers tests/test_queue_a.py\n"
            "- [ ] two covers tests/test_queue_a.py and tests/test_loop_c.py\n")
    part = _partition(text)
    assert any("matches 2 children" in r for r in part.ambiguous)


def test_a_glob_matching_no_files_is_ambiguous():
    text = ("# D\n\n## Decompose\n\nby: deliverable\n\n"
            "## Deliverables\n\n"
            "- real work under packages/queue/a.py\n"
            "- a typo'd claim under docs/nope.py\n")
    part = _partition(text)
    assert any("match no files" in r for r in part.ambiguous)


def test_a_scope_mention_naming_no_repo_file_is_ambiguous():
    # criteria-derived scope (no <!-- scope --> marker): a cited path that
    # names no repo file can never be claimed safely.
    text = ("# D\n\n## Decompose\n\nby: package\n\n"
            "## Completion criteria\n\n"
            "- [ ] packages/queue/a.py works\n"
            "- [ ] packages/loop/c.py works\n"
            "- [ ] docs/missing.py works\n")
    part = _partition(text)
    assert any("docs/missing.py" in r and "no file in the repo" in r
               for r in part.ambiguous)


def test_criteria_derived_scope_partitions_by_mention_group():
    text = ("# D\n\n## Decompose\n\nby: package\n\n"
            "## Completion criteria\n\n"
            "- [ ] packages/queue/a.py works\n"
            "- [ ] packages/queue/b.py works\n"
            "- [ ] packages/loop/c.py works\n")
    part = _partition(text)
    assert part.ambiguous == []
    assert {i.title for i in part.items} == {"packages/loop", "packages/queue"}


# --- the bounds ------------------------------------------------------------------------


def test_over_the_configured_cap_is_ambiguous_not_clamped():
    text = ("# D\n\n## Decompose\n\nby: deliverable\n\n"
            "## Deliverables\n\n"
            + "\n".join(f"- entry {i} under tests/test_{i}.py"
                        for i in range(1, 6)) + "\n")
    part = _partition(text, max_children=4)
    assert len(part.items) == 5                    # computed, then refused
    assert any("over the spawn cap 4" in r for r in part.ambiguous)


def test_by_criteria_groups_under_the_cap_never_truncates():
    text = ("# D\n\n## Decompose\n\nby: criteria\n\n"
            "## Completion criteria\n\n"
            + "\n".join(f"- [ ] criterion {i} lands tests/test_{i}.py"
                        for i in range(1, 6)) + "\n")
    part = _partition(text, max_children=4)
    assert part.ambiguous == []
    assert len(part.items) == 3                    # five criteria in chunks of two


def test_a_marker_max_overrides_the_default_cap():
    text = ("# D\n\n## Decompose\n\nby: deliverable\nmax: 3\n\n"
            "## Deliverables\n\n"
            + "\n".join(f"- entry {i} under tests/test_{i}.py"
                        for i in range(1, 5)) + "\n")
    part = _partition(text, max_children=4)
    assert any("over the spawn cap 3" in r for r in part.ambiguous)


def test_a_depth_capped_parent_is_ambiguous():
    part = _partition(SCOPE_TWO_PKGS, parent_depth=2, max_depth=2)
    assert any("at the max_depth 2" in r for r in part.ambiguous)


def test_an_unreadable_depth_row_is_ambiguous():
    part = _partition(SCOPE_TWO_PKGS, parent_depth="two")
    assert any("unreadable" in r for r in part.ambiguous)


def test_a_malformed_marker_partitions_to_ambiguous_with_no_items():
    part = _partition("## Decompose\n\nby: vibes\n")
    assert part.items == []
    assert any("by:" in r for r in part.ambiguous)


# --- the render -----------------------------------------------------------------------


def test_emit_lines_round_trips_through_subtasks_parse():
    part = _partition(SCOPE_TWO_PKGS)
    lines = decomp.emit_lines(part)
    parsed = subtasks.parse("## Sub-tasks\n\n" + "\n".join(lines) + "\n")
    assert parsed.malformed == []
    assert len(parsed.items) == len(part.items)
    assert all(not i.checked for i in parsed.items)
    assert {i.title for i in parsed.items} == {"packages/loop", "packages/queue"}


def test_emit_lines_every_line_is_one_unchecked_item():
    text = ("# D\n\n## Decompose\n\nby: criteria\n\n"
            "## Completion criteria\n\n"
            "- [ ] cover packages/queue/a.py\n"
            "- [ ] cover packages/loop/c.py\n"
            "- [ ] cover packages/board/e.py\n")
    part = _partition(text)
    for line in decomp.emit_lines(part):
        parsed = subtasks.parse("## Sub-tasks\n\n" + line + "\n")
        assert parsed.malformed == []
        assert len(parsed.items) == 1 and not parsed.items[0].checked


def test_emit_rows_renders_the_sourced_mode_seam():
    lines = decomp.emit_rows([
        ("fix the parser", "fix", "devin", "packages/queue/**"),
        ("write the docs", "docs", "-", "docs/**", "fix_the_parser"),
    ])
    assert lines[0] == "- [ ] fix the parser | fix | devin | packages/queue/**"
    assert lines[1].endswith("| after fix_the_parser")


def test_partition_hash_is_stable_and_sensitive():
    part = _partition(SCOPE_TWO_PKGS)
    again = _partition(SCOPE_TWO_PKGS)
    assert decomp.partition_hash(part) == decomp.partition_hash(again)
    other = _partition(SCOPE_ONE_DIR)
    assert decomp.partition_hash(part) != decomp.partition_hash(other)


# --- splice ----------------------------------------------------------------------------


def test_splice_inserts_a_fresh_section_ahead_of_the_queue_block():
    text = "# D\n\nbody\n\n<!-- queue:start -->\n\n<!-- queue:end -->\n"
    out = decomp.splice(text, ["- [ ] a | k | d | s", "- [ ] b | k | d | s"])
    assert "## Sub-tasks" in out
    assert out.index("## Sub-tasks") < out.index("<!-- queue:start -->")
    assert subtasks.parse(out).malformed == []


def test_splice_replaces_an_existing_section():
    text = ("# D\n\n## Sub-tasks\n\n- [ ] old | k | d | s\n\n## Notes\n\nx\n")
    out = decomp.splice(text, ["- [ ] new | k | d | s"])
    assert "- [ ] new | k | d | s" in out
    assert "- [ ] old | k | d | s" not in out
    assert "## Notes" in out


def test_splice_an_ambiguous_partition_marks_every_line_question():
    part = decomp.Partition(rule="package", items=[
        decomp.Item("packages/queue", None, None, "packages/queue/**",
                    ("packages/queue/**",)),
        decomp.Item("packages/loop", None, None, "packages/loop/**",
                    ("packages/loop/**",)),
    ], ambiguous=["x.py matches 2 children"])
    out = decomp.splice("# D\n", decomp.emit_lines(part),
                        ambiguous=part.ambiguous, rule=part.rule)
    assert "> decompose: package — 1 of 2 items ambiguous" in out
    parsed = subtasks.parse(out)
    assert parsed.items == []                       # nothing is spawnable
    assert all(line.startswith("- [?]") for line in parsed.malformed)
    assert len(parsed.malformed) == 2
    assert all("AMBIGUOUS" in line for line in parsed.malformed)


def test_splice_an_empty_ambiguous_draft_lists_the_reasons():
    part = decomp.Partition(rule="decompose", items=[],
                            ambiguous=["by: vibes is not one of the rules"])
    out = decomp.splice("# D\n", [], ambiguous=part.ambiguous, rule="decompose")
    parsed = subtasks.parse(out)
    assert parsed.items == []
    assert len(parsed.malformed) == 1
    assert "by: vibes" in parsed.malformed[0]


def test_has_spawned_sees_progress_on_either_mark():
    assert not decomp.has_spawned("# D\n\n## Sub-tasks\n\n- [ ] a | k | d | s\n")
    assert decomp.has_spawned("# D\n\n## Sub-tasks\n\n- [x] a → Child.md\n")
    assert decomp.has_spawned("# D\n\n## Sub-tasks\n\n- [ ] a | k | d | s\n"
                              "- [x] b → Child.md\n")
    # and on another section name (the order-file ## Next steps)
    assert decomp.has_spawned("# D\n\n## Next steps\n\n- [x] a → Child.md\n",
                              "## Next steps")


# --- the `after <slug>` fifth field -----------------------------------------------------


def test_the_fifth_after_field_parses():
    parsed = subtasks.parse("## Sub-tasks\n\n"
                            "- [ ] first phase | fix | devin | phase one\n"
                            "- [ ] second phase | fix | devin | phase two | after first_phase\n")
    assert parsed.malformed == []
    assert parsed.items[0].after is None
    assert parsed.items[1].after == "first_phase"


def test_a_bad_fifth_field_is_malformed_like_any_bad_line():
    parsed = subtasks.parse("## Sub-tasks\n\n- [ ] b | k | d | s | nope a\n")
    assert parsed.items == []
    assert parsed.malformed == ["- [ ] b | k | d | s | nope a"]


SEQUENTIAL = """# D

## Sub-tasks

- [ ] first phase | fix | devin | phase one
- [ ] second phase | fix | devin | phase two | after first_phase
"""


def test_materialize_the_after_line_writes_depends_on(ws):
    parent = _live_parent(ws, body=SEQUENTIAL + "\n")
    items = subtasks.parse(parent.read_text(encoding="utf-8")).items
    first = subtasks.materialize("DemoRepo", "Parent_Directive.md", items[0],
                                 actor="devin")
    assert "error" not in first, first
    second = subtasks.materialize("DemoRepo", "Parent_Directive.md", items[1],
                                  actor="devin")
    assert "error" not in second, second
    state = store.read_state(ws / "docs" / "directives" / second["file"])
    assert state.depends_on == ["Parent__1_first_phase_Directive.md"], state
    text = (ws / "docs" / "directives" / second["file"]).read_text(encoding="utf-8")
    assert "| Depends on | Parent__1_first_phase_Directive.md |" in text


def test_the_after_edge_holds_until_the_first_child_is_done(ws):
    parent = _live_parent(ws, body=SEQUENTIAL + "\n")
    items = subtasks.parse(parent.read_text(encoding="utf-8")).items
    subtasks.materialize("DemoRepo", "Parent_Directive.md", items[0], actor="devin")
    second = subtasks.materialize("DemoRepo", "Parent_Directive.md", items[1],
                                  actor="devin")
    second_state = store.read_state(ws / "docs" / "directives" / second["file"])
    unmet = gates.unmet("DemoRepo", second_state, config.WORKSPACE_ROOT)
    assert any("Parent__1_first_phase" in line for line in unmet)
    first_path = ws / "docs" / "directives" / "Parent__1_first_phase_Directive.md"
    first_path.write_text("# D\n\n" + qb.render(qb.QueueState(
        "Done", "devin", parent="Parent_Directive.md", depth=1)) + "\n",
        encoding="utf-8")
    unmet = gates.unmet("DemoRepo", second_state, config.WORKSPACE_ROOT)
    assert not any("Parent__1_first_phase" in line for line in unmet)


def test_after_resolves_through_the_checklist_position_when_unspawned(ws):
    """Create the second child before the first exists: the slug still resolves
    — to the name the first line's own position will mint."""
    _live_parent(ws, body=SEQUENTIAL + "\n")
    out = service.create("DemoRepo", "second_phase", parent="Parent_Directive.md",
                         status="Queued", title="second phase", body="b",
                         assigned_to="devin", actor="devin",
                         depends_on="first_phase")
    assert "error" not in out, out
    state = store.read_state(ws / "docs" / "directives" / out["file"])
    assert state.depends_on == ["Parent__1_first_phase_Directive.md"]


def test_after_an_unknown_slug_refuses_the_create(ws):
    _live_parent(ws, body=SEQUENTIAL + "\n")
    out = service.create("DemoRepo", "second_phase", parent="Parent_Directive.md",
                         status="Queued", title="second phase", body="b",
                         assigned_to="devin", actor="devin",
                         depends_on="nonexistent")
    assert "names no sibling" in out["error"], out


def test_a_declared_lines_after_reaches_create_via_the_run_path(ws):
    """The prompt-driven create_directive path reads the line's `after` too —
    the dependency is the author's declared order, not a caller's option."""
    _live_parent(ws, body=SEQUENTIAL + "\n")
    service.create("DemoRepo", "first_phase", parent="Parent_Directive.md",
                   status="Queued", title="first phase", body="b",
                   assigned_to="devin", actor="devin")
    out = service.create("DemoRepo", "second_phase", parent="Parent_Directive.md",
                         status="Queued", title="second phase", body="b",
                         assigned_to="devin", actor="devin")
    state = store.read_state(ws / "docs" / "directives" / out["file"])
    assert state.depends_on == ["Parent__1_first_phase_Directive.md"]


# --- priority carries through create ----------------------------------------------------


def test_create_carries_the_parents_priority_row(ws):
    _live_parent(ws, priority="high", body=SEQUENTIAL + "\n")
    out = service.create("DemoRepo", "first_phase", parent="Parent_Directive.md",
                         status="Queued", title="first phase", body="b",
                         assigned_to="devin", actor="devin")
    assert "error" not in out, out
    state = store.read_state(ws / "docs" / "directives" / out["file"])
    assert state.priority == "high"
    text = (ws / "docs" / "directives" / out["file"]).read_text(encoding="utf-8")
    assert "| Priority | high |" in text


def test_a_priority_less_parent_leaves_the_child_rowless(ws):
    _live_parent(ws, body=SEQUENTIAL + "\n")
    out = service.create("DemoRepo", "first_phase", parent="Parent_Directive.md",
                         status="Queued", title="first phase", body="b",
                         assigned_to="devin", actor="devin")
    state = store.read_state(ws / "docs" / "directives" / out["file"])
    assert state.priority is None
    text = (ws / "docs" / "directives" / out["file"]).read_text(encoding="utf-8")
    assert "| Priority |" not in text
