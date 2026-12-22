"""Sub-tasks phase 2: the spawn verb (service.create + create_directive) and the
`## Sub-tasks` checklist expander (subtasks.py). Seams only — fixtures write
directive files into the conftest repo under a patched WORKSPACE_ROOT; no live
queue, no real dispatch."""

from pathlib import Path

import pytest

from directive_queue_mcp import config, queue_block as qb, scanner, service, store, subtasks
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


def _spawn(repo, filename="piece", *, parent="Parent_Directive.md", status="Queued",
           title="Do the piece", body="The piece of work.", assigned_to="devin",
           actor="devin", **kw):
    return service.create("DemoRepo", filename, parent=parent, status=status,
                          title=title, body=body, assigned_to=assigned_to, actor=actor,
                          **kw)


# --- happy path ---------------------------------------------------------------


def test_create_writes_a_valid_child_and_logs_both_sides(ws):
    parent = _live_parent(ws)
    out = _spawn(ws)
    assert out["file"] == "Parent__1_piece_Directive.md", out
    child = ws / "docs" / "directives" / out["file"]
    state = store.read_state(child)
    assert state.status == "Queued"
    assert state.parent == "Parent_Directive.md"
    assert state.depth == 1
    assert state.assigned_to == "devin"
    # Both sides of the link are logged: the child's first entry names the actor
    # and the parent; the parent's log carries the mirror line.
    assert "devin" in state.log[-1]
    assert "none → Queued" in state.log[-1]
    assert "spawned under Parent_Directive.md" in state.log[-1]
    parent_log = store.read_state(parent).log
    assert parent_log[-1].endswith("spawned Parent__1_piece_Directive.md by devin")
    # The written file scans as an ordinary queued directive.
    info = scanner.parse_directive("DemoRepo", child)
    assert info.has_queue_block and info.status == "Queued" and info.is_actionable


def test_create_depth_increments_and_base_branch_inherits(ws):
    _live_parent(ws, depth=1, branch="directive/demorepo-parent-directive")
    out = _spawn(ws)
    assert out["depth"] == 2
    assert out["base_branch"] == "directive/demorepo-parent-directive"
    state = store.read_state(ws / "docs" / "directives" / out["file"])
    assert state.depth == 2
    assert state.base_branch == "directive/demorepo-parent-directive"


def test_create_base_branch_dash_when_the_parent_has_no_branch(ws):
    _live_parent(ws)   # no Branch row
    out = _spawn(ws)
    assert out["base_branch"] is None          # renders "| Base branch | - |"
    text = (ws / "docs" / "directives" / out["file"]).read_text(encoding="utf-8")
    assert "| Base branch | - |" in text


def test_create_assigned_to_defaults_to_the_parents(ws):
    _live_parent(ws)   # assigned to devin
    out = _spawn(ws, assigned_to=None)
    assert out["assigned_to"] == "devin"
    out = _spawn(ws, "other", assigned_to="claude")
    assert out["assigned_to"] == "claude"


def test_create_uses_the_lowest_unused_index(ws):
    _live_parent(ws)
    _write(ws, "Parent__2_second_Directive.md",
           qb.QueueState("Queued", "devin", parent="Parent_Directive.md", depth=1))
    out = _spawn(ws, "first")
    assert out["file"] == "Parent__1_first_Directive.md"   # the gap is filled
    out = _spawn(ws, "third")
    assert out["file"] == "Parent__3_third_Directive.md"


def test_create_accepts_a_full_filename_matching_the_convention(ws):
    _live_parent(ws)
    out = _spawn(ws, "Parent__1_mine_Directive.md")
    assert out["file"] == "Parent__1_mine_Directive.md"
    assert (ws / "docs" / "directives" / "Parent__1_mine_Directive.md").exists()


def test_create_draft_for_a_delegate_actor(ws):
    _live_parent(ws)
    out = _spawn(ws, status="Draft", actor="devin-overseer")
    assert out["status"] == "Draft", out


# --- refusals -------------------------------------------------------------------


def test_create_requires_a_parent(ws):
    out = _spawn(ws, parent="")
    assert "parent is required" in out["error"]
    out = _spawn(ws, parent=None)
    assert "parent is required" in out["error"]


def test_create_refuses_an_unknown_actor(ws):
    _live_parent(ws)
    # conftest strips DQ_ACTOR, so current_actor() is "unknown".
    out = _spawn(ws, actor=None)
    assert "unknown actor" in out["error"]


def test_create_refuses_a_missing_parent_file(ws):
    out = _spawn(ws, parent="Nobody_Directive.md")
    assert "not found" in out["error"]


@pytest.mark.parametrize("dead", ["Draft", "Queued", "Approved", "Done", "Blocked", "Superseded"])
def test_create_refuses_a_parent_that_is_not_live(ws, dead):
    _write(ws, "Parent_Directive.md", qb.QueueState(dead, "devin"))
    out = _spawn(ws)
    assert "live parent" in out["error"], out
    assert not (ws / "docs" / "directives" / "Parent__1_piece_Directive.md").exists()


def test_create_under_a_review_parent_is_live(ws):
    _write(ws, "Parent_Directive.md", qb.QueueState("Review", "devin", "directive/x"))
    out = _spawn(ws)
    assert out["file"] == "Parent__1_piece_Directive.md", out


def test_create_refuses_an_unknown_repo(ws):
    out = service.create("NoSuchRepo", "x", parent="P.md", status="Queued",
                         title="t", body="b", assigned_to="devin", actor="devin")
    assert "no repo" in out["error"]


def test_create_refuses_a_protected_repo(ws, monkeypatch):
    _live_parent(ws)
    monkeypatch.setattr(config, "PROTECTED_REPOS", frozenset({"DemoRepo"}))
    out = _spawn(ws)
    assert "protected" in out["error"]


def test_create_refuses_past_the_depth_cap(ws):
    _live_parent(ws, depth=2)   # default [queue] max_depth 2: a child would be 3
    out = _spawn(ws)
    assert "depth cap" in out["error"]
    assert not (ws / "docs" / "directives" / "Parent__1_piece_Directive.md").exists()


def test_create_at_the_depth_cap_still_spawns(ws):
    _live_parent(ws, depth=1)   # child depth 2 == default max_depth 2
    out = _spawn(ws)
    assert out["depth"] == 2, out


def test_create_depth_cap_env_override(ws, monkeypatch):
    monkeypatch.setenv("DQ_MAX_DEPTH", "0")
    _live_parent(ws)
    out = _spawn(ws)
    assert "depth cap" in out["error"]


def test_create_refuses_a_malformed_parent_depth(ws):
    _live_parent(ws, depth="two")
    out = _spawn(ws)
    assert "malformed Depth" in out["error"]


def test_create_refuses_past_the_children_cap(ws, monkeypatch):
    monkeypatch.setenv("DQ_MAX_CHILDREN", "2")
    _live_parent(ws)
    # Terminal children still count — the cap is on total fan-out, not open work.
    _write(ws, "Parent__1_a_Directive.md",
           qb.QueueState("Done", "devin", parent="Parent_Directive.md", depth=1))
    _write(ws, "Parent__2_b_Directive.md",
           qb.QueueState("Queued", "devin", parent="Parent_Directive.md", depth=1))
    out = _spawn(ws, "c")
    assert "children cap" in out["error"]
    assert not (ws / "docs" / "directives" / "Parent__3_c_Directive.md").exists()


@pytest.mark.parametrize("bad", ["Approved", "In progress", "Review", "Done", "Superseded"])
def test_create_status_must_be_queued_or_draft(ws, bad):
    _live_parent(ws)
    out = _spawn(ws, status=bad)
    assert "Queued or Draft" in out["error"], out


def test_create_draft_is_refused_for_non_human_actors(ws):
    _live_parent(ws)
    out = _spawn(ws, status="Draft", actor="devin")
    assert "Draft is for human or delegate" in out["error"]
    out = _spawn(ws, status="Draft", actor="robert-claude")
    assert out["status"] == "Draft", out


@pytest.mark.parametrize("bad_name", [
    "Parent__1_Directive.md",            # no slug
    "Parent__x_slug_Directive.md",       # non-numeric index
    "Other__1_slug_Directive.md",        # wrong stem
    "Parent__1_my slug_Directive.md",    # space in the slug
    "Parent__1_slug.md",                 # missing _Directive suffix
])
def test_create_refuses_a_bad_filename(ws, bad_name):
    _live_parent(ws)
    out = _spawn(ws, bad_name)
    assert "error" in out, out
    assert not (ws / "docs" / "directives" / bad_name).exists()


def test_create_refuses_an_index_that_is_not_the_lowest_unused(ws):
    _live_parent(ws)
    out = _spawn(ws, "Parent__3_skip_Directive.md")
    assert "lowest unused (1)" in out["error"]


def test_create_refuses_a_bad_slug(ws):
    _live_parent(ws)
    out = _spawn(ws, "bad slug!")
    assert "slug" in out["error"]


def test_create_never_clobbers_an_existing_file(ws):
    _live_parent(ws)
    _write(ws, "Parent__1_taken_Directive.md")   # a stray file, not a child
    out = _spawn(ws, "Parent__1_taken_Directive.md")
    assert "already exists" in out["error"]
    assert store.read_state(ws / "docs" / "directives" / "Parent__1_taken_Directive.md").status is None


def test_create_refuses_an_unknown_assignee(ws):
    _live_parent(ws)
    out = _spawn(ws, assigned_to="nobody")
    assert "assigned_to" in out["error"]


# --- the `## Sub-tasks` checklist ------------------------------------------------

PARENT_WITH_SUBTASKS = """# Parent

## 1. Why this exists

x

## Sub-tasks

- [ ] write tests for parser | tests | devin | cover the error branches
- [ ] document the verb | docs | - | one README paragraph
- [x] already done → Parent__1_already_done_Directive.md
- a stray bullet, not a checkbox
- [ ] malformed | only-two

## 4. Completion criteria

- [ ] done
"""


def test_parse_subtasks_items_and_malformed():
    parsed = subtasks.parse(PARENT_WITH_SUBTASKS)
    assert len(parsed.items) == 3
    first = parsed.items[0]
    assert first.title == "write tests for parser"
    assert first.kind == "tests"
    assert first.assignee == "devin"
    assert first.scope == "cover the error branches"
    assert not first.checked
    second = parsed.items[1]
    assert second.assignee is None    # "-" means inherit the parent's
    checked = parsed.items[2]
    assert checked.checked
    assert checked.title == "already done"
    assert checked.spawned == "Parent__1_already_done_Directive.md"
    assert parsed.malformed == ["- a stray bullet, not a checkbox",
                                "- [ ] malformed | only-two"]


def test_parse_subtasks_absent_section_is_empty():
    parsed = subtasks.parse("# D\n\nno section here\n")
    assert parsed.items == [] and parsed.malformed == []


def test_parse_subtasks_ends_at_the_next_h2():
    text = "## Sub-tasks\n\n- [ ] a | tests | devin | scope\n\n## Next\n\n- [ ] b | t | d | s\n"
    parsed = subtasks.parse(text)
    assert [i.title for i in parsed.items] == ["a"]


def test_check_off_rewrites_the_line():
    item = subtasks.parse(PARENT_WITH_SUBTASKS).items[0]
    new = subtasks.check_off(PARENT_WITH_SUBTASKS, item,
                             "Parent__1_write_tests_for_parser_Directive.md")
    assert "- [x] write tests for parser → Parent__1_write_tests_for_parser_Directive.md" in new
    assert "- [ ] write tests for parser" not in new
    assert "- [ ] document the verb | docs | - | one README paragraph" in new


def test_check_off_returns_none_when_the_line_is_gone():
    item = subtasks.parse(PARENT_WITH_SUBTASKS).items[0]
    assert subtasks.check_off("# different\n", item, "x.md") is None


def test_materialize_spawns_the_child_and_ticks_the_line(ws):
    parent = _live_parent(ws, body=PARENT_WITH_SUBTASKS + "\n")
    item = subtasks.parse(parent.read_text(encoding="utf-8")).items[0]
    out = subtasks.materialize("DemoRepo", "Parent_Directive.md", item, actor="devin")
    assert out["file"] == "Parent__1_write_tests_for_parser_Directive.md", out
    assert out["ticked"] == item.line_no
    text = parent.read_text(encoding="utf-8")
    assert "- [x] write tests for parser → Parent__1_write_tests_for_parser_Directive.md" in text
    child_path = ws / "docs" / "directives" / out["file"]
    state = store.read_state(child_path)
    assert state.status == "Queued" and state.parent == "Parent_Directive.md"
    assert state.depth == 1 and state.assigned_to == "devin"
    body = child_path.read_text(encoding="utf-8")
    assert "child of Parent_Directive.md: your scope is the subset named above; never widen it" in body
    assert "cover the error branches" in body


def test_materialize_inherits_assignee_and_propagates_the_refusal(ws):
    parent = _live_parent(ws, body=PARENT_WITH_SUBTASKS + "\n")
    items = subtasks.parse(parent.read_text(encoding="utf-8")).items
    # "-" assignee: the child takes the parent's own assignee (devin).
    out = subtasks.materialize("DemoRepo", "Parent_Directive.md", items[1], actor="devin")
    assert out["assigned_to"] == "devin", out
    # A refused spawn (parent not live) leaves the line unticked.
    _write(ws, "Dead_Directive.md", qb.QueueState("Done", "devin"),
           body=PARENT_WITH_SUBTASKS + "\n")
    out = subtasks.materialize("DemoRepo", "Dead_Directive.md", items[0], actor="devin")
    assert "live parent" in out["error"]
    assert "- [ ] write tests for parser" in (ws / "docs" / "directives" / "Dead_Directive.md").read_text(encoding="utf-8")


def test_materialize_refuses_an_already_checked_item(ws):
    item = subtasks.parse(PARENT_WITH_SUBTASKS).items[2]
    out = subtasks.materialize("DemoRepo", "Parent_Directive.md", item, actor="devin")
    assert "already materialized as Parent__1_already_done_Directive.md" in out["error"]


# --- the Policy stamp (sub-tasks spec S8) ----------------------------------------


def test_create_stamps_a_declared_child(ws):
    """A create call matching a `## Sub-tasks` line earns `subtask:<kind>`."""
    _live_parent(ws, body=PARENT_WITH_SUBTASKS + "\n")
    out = _spawn(ws, title="write tests for parser")
    assert out["policy"] == "subtask:tests", out
    state = store.read_state(ws / "docs" / "directives" / out["file"])
    assert state.policy == "subtask:tests"
    text = (ws / "docs" / "directives" / out["file"]).read_text(encoding="utf-8")
    assert "| Policy | subtask:tests |" in text


def test_create_stamps_on_a_slug_match(ws):
    """The prompt-driven path may slug the filename differently than the title;
    either signal matching the line is enough to declare the child."""
    _live_parent(ws, body=PARENT_WITH_SUBTASKS + "\n")
    out = _spawn(ws, "document_the_verb", title="docs work")
    assert out["policy"] == "subtask:docs", out


def test_create_without_a_declared_line_gets_no_stamp(ws):
    """A child the parent never declared can never auto-approve: no Policy row."""
    _live_parent(ws, body=PARENT_WITH_SUBTASKS + "\n")
    out = _spawn(ws, "invented", title="invented work")
    assert out["policy"] is None, out
    state = store.read_state(ws / "docs" / "directives" / out["file"])
    assert state.policy is None
    text = (ws / "docs" / "directives" / out["file"]).read_text(encoding="utf-8")
    assert "| Policy |" not in text


def test_create_on_a_parent_with_no_checklist_gets_no_stamp(ws):
    _live_parent(ws)
    out = _spawn(ws)
    assert out["policy"] is None


def test_create_stamps_a_dash_kind_as_bare_subtask(ws):
    """`kind: -` still marks the child as declared; the tick's kind list decides."""
    _live_parent(ws, body="# D\n\n## Sub-tasks\n\n- [ ] tidy up | - | devin | sweep\n")
    out = _spawn(ws, title="tidy up")
    assert out["policy"] == "subtask", out


def test_a_checked_line_does_not_stamp_a_respawn(ws):
    """A ticked-off line was already materialised — respawning its title is not
    a fresh declaration."""
    _live_parent(ws, body=PARENT_WITH_SUBTASKS + "\n")
    out = _spawn(ws, "other", title="already done")
    assert out["policy"] is None


def test_materialize_stamps_the_child(ws):
    parent = _live_parent(ws, body=PARENT_WITH_SUBTASKS + "\n")
    item = subtasks.parse(parent.read_text(encoding="utf-8")).items[0]
    out = subtasks.materialize("DemoRepo", "Parent_Directive.md", item, actor="devin")
    state = store.read_state(ws / "docs" / "directives" / out["file"])
    assert state.policy == "subtask:tests"


# --- the new config caps ----------------------------------------------------------


def test_queue_caps_default_and_env_override(monkeypatch):
    monkeypatch.delenv("DQ_MAX_DEPTH", raising=False)
    monkeypatch.delenv("DQ_MAX_CHILDREN", raising=False)
    assert config.queue_max_depth() == 2
    assert config.queue_max_children() == 4
    monkeypatch.setenv("DQ_MAX_DEPTH", "3")
    monkeypatch.setenv("DQ_MAX_CHILDREN", "1")
    assert config.queue_max_depth() == 3
    assert config.queue_max_children() == 1
    monkeypatch.setenv("DQ_MAX_DEPTH", "bogus")
    assert config.queue_max_depth() == 2     # malformed env falls back, never raises


def test_queue_caps_read_agentflow_config(monkeypatch, tmp_path):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text("[queue]\nmax_depth = 5\nmax_children = 9\n", encoding="utf-8")
    monkeypatch.delenv("DQ_MAX_DEPTH", raising=False)
    monkeypatch.delenv("DQ_MAX_CHILDREN", raising=False)
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    assert config.queue_max_depth() == 5
    assert config.queue_max_children() == 9


# --- claude lanes on children (Claude_Model_Lanes §3.2/§3.4) --------------------


def _claude_parent(ws, model=None, body="# D\n", **fields):
    """A live parent running a claude lane (`model` is its own `Model` row;
    None = it launched on the install's claude_default_lane)."""
    return _write(ws, "Parent_Directive.md",
                  qb.QueueState("In progress", "claude", model=model, **fields),
                  body=body)


def _spawn_claude(ws, filename="piece", model=None, kind=None, **kw):
    return service.create("DemoRepo", filename, parent="Parent_Directive.md",
                          status="Queued", title="Do the piece",
                          body="The piece of work.", assigned_to="claude",
                          actor="claude", model=model, kind=kind, **kw)


def test_a_kind_row_defaults_the_childs_lane(ws):
    """§5 case 6: `kind="inventory"` with no Model stamps haiku - the kind's
    lane - as the child's Model row, and the Kind row survives the write."""
    _live_parent(ws)
    out = _spawn_claude(ws, kind="inventory")
    assert out["model"] == "haiku" and out["kind"] == "inventory", out
    child = ws / "docs" / "directives" / out["file"]
    state = store.read_state(child)
    assert state.model == "haiku" and state.kind == "inventory"
    assert "| Kind | inventory |" in child.read_text(encoding="utf-8")


def test_an_explicit_model_beats_the_kind_default(ws):
    _live_parent(ws)
    out = _spawn_claude(ws, kind="inventory", model="sonnet")
    assert out["model"] == "sonnet", out


def test_an_unknown_kind_means_no_lane_default(ws):
    """A kind outside the table stamps no Model row - the child launches on
    the install's claude_default_lane like any rowless directive."""
    _live_parent(ws)
    out = _spawn_claude(ws, kind="paperwork")
    assert out["model"] is None and out["kind"] == "paperwork", out


def test_a_haiku_parent_refuses_an_opus_child(ws):
    """§5 case 7: the ceiling is a refusal, not a downgrade - the author asked
    for a lane the parent cannot grant."""
    _claude_parent(ws, model="haiku")
    out = _spawn_claude(ws, model="opus")
    assert "lane ceiling" in out["error"]
    assert "haiku" in out["error"] and "opus" in out["error"]
    assert not (ws / "docs" / "directives" / "Parent__1_piece_Directive.md").exists()


def test_a_sonnet_parent_refuses_a_fable_child(ws):
    _claude_parent(ws, model="sonnet")
    out = _spawn_claude(ws, model="fable")
    assert "opus/fable require an opus/fable parent" in out["error"]


def test_a_devin_parent_may_not_spawn_an_opus_child(ws):
    """§3.4 literally: opus/fable children need an opus/fable PARENT - a devin
    run is not one, so the explicit row refuses rather than riding through."""
    _live_parent(ws)
    out = _spawn_claude(ws, model="opus")
    assert "opus/fable require an opus/fable parent" in out["error"]


def test_an_opus_parent_may_spawn_an_opus_child(ws):
    _claude_parent(ws, model="opus")
    out = _spawn_claude(ws, model="opus")
    assert out["model"] == "opus", out


def test_a_kind_default_caps_down_to_a_weaker_parent(ws):
    """A haiku parent's `review` child caps down to haiku - not refused, the
    kind's default yields to the ceiling."""
    _claude_parent(ws, model="haiku")
    out = _spawn_claude(ws, kind="review")
    assert out["model"] == "haiku", out


def test_a_rowless_child_under_a_haiku_parent_is_stamped_haiku(ws):
    """Without the stamp the rowless child would launch on the install's
    sonnet default - quietly stronger than its haiku parent."""
    _claude_parent(ws, model="haiku")
    out = _spawn_claude(ws)
    assert out["model"] == "haiku", out


def test_a_rowless_child_under_a_sonnet_parent_stays_rowless(ws):
    """The sonnet default is inside a sonnet ceiling: no stamp needed."""
    _claude_parent(ws, model="sonnet")
    out = _spawn_claude(ws)
    assert out["model"] is None, out


def test_a_rowless_child_under_a_rowless_claude_parent_stays_rowless(ws):
    """A parent on the default lane (sonnet) binds nothing above it."""
    _claude_parent(ws)
    out = _spawn_claude(ws)
    assert out["model"] is None, out


def test_a_devin_childs_model_row_is_verbatim(ws):
    """The lane table only rules claude children: a devin child's `Model` row
    stamps as written and is catalog-checked at approve like any hand row."""
    _live_parent(ws)
    out = _spawn(ws, model="swe-1.5")
    assert out["model"] == "swe-1.5", out
    state = store.read_state(ws / "docs" / "directives" / out["file"])
    assert state.model == "swe-1.5"


def test_a_bad_kind_is_refused_but_an_unknown_one_stamps(ws):
    _live_parent(ws)
    out = _spawn_claude(ws, kind="a | b")
    assert "kind" in out["error"]


def test_materialize_stamps_the_kind_and_its_lane_default(ws):
    """The checklist path carries the kind column through to the child's rows."""
    _claude_parent(ws, model="sonnet",
                   body="# D\n\n## Sub-tasks\n\n"
                        "- [ ] sweep the repo | inventory | claude | list every TODO\n")
    item = subtasks.parse(
        (ws / "docs" / "directives" / "Parent_Directive.md").read_text(encoding="utf-8")
    ).items[0]
    out = subtasks.materialize("DemoRepo", "Parent_Directive.md", item, actor="claude")
    assert out["model"] == "haiku" and out["kind"] == "inventory", out
    state = store.read_state(ws / "docs" / "directives" / out["file"])
    assert state.model == "haiku" and state.kind == "inventory"


# --- the splitter: expand (Queue_Fanout_Fanin) -----------------------------------


def test_expand_spawns_one_child_per_line_and_ticks_each(ws):
    """The splitter: N unchecked lines -> N Queued children, each linked back
    to the parent, each line rewritten `- [x] title -> <child>`."""
    parent = _live_parent(ws, body=PARENT_WITH_SUBTASKS + "\n")
    out = subtasks.expand("DemoRepo", "Parent_Directive.md", actor="devin")
    assert out["spawned"] == ["Parent__1_write_tests_for_parser_Directive.md",
                              "Parent__2_document_the_verb_Directive.md"], out
    assert out["refused"] == []
    text = parent.read_text(encoding="utf-8")
    assert "- [x] write tests for parser → Parent__1_write_tests_for_parser_Directive.md" in text
    assert "- [x] document the verb → Parent__2_document_the_verb_Directive.md" in text
    for name in out["spawned"]:
        state = store.read_state(ws / "docs" / "directives" / name)
        assert state.status == "Queued"
        assert state.parent == "Parent_Directive.md"
        assert state.depth == 1
    # The "-" assignee line inherited the parent's devin; malformed lines are
    # reported, never expanded.
    second = store.read_state(ws / "docs" / "directives" / out["spawned"][1])
    assert second.assigned_to == "devin" and second.policy == "subtask:docs"
    assert out["malformed"] == ["- a stray bullet, not a checkbox",
                                "- [ ] malformed | only-two"]


def test_expand_children_inherit_the_parents_base_branch(ws):
    """Stacked children, not colliding ones: every child of a branched parent
    bases on the parent's branch (sub-tasks spec S5)."""
    _live_parent(ws, branch="directive/demorepo-parent-directive",
                 body="# D\n\n## Sub-tasks\n\n"
                      "- [ ] part one | fix | devin | first half\n"
                      "- [ ] part two | fix | devin | second half\n")
    out = subtasks.expand("DemoRepo", "Parent_Directive.md", actor="devin")
    assert len(out["spawned"]) == 2, out
    for name in out["spawned"]:
        state = store.read_state(ws / "docs" / "directives" / name)
        assert state.base_branch == "directive/demorepo-parent-directive"


def test_expand_on_a_dead_parent_refuses_every_line(ws):
    _write(ws, "Parent_Directive.md", qb.QueueState("Done", "devin"),
           body=PARENT_WITH_SUBTASKS + "\n")
    out = subtasks.expand("DemoRepo", "Parent_Directive.md", actor="devin")
    assert out["spawned"] == []
    assert len(out["refused"]) == 2
    assert all("live parent" in line for line in out["refused"])
    assert "- [ ] write tests for parser" in \
        (ws / "docs" / "directives" / "Parent_Directive.md").read_text(encoding="utf-8")


def test_expand_holds_the_depth_cap(ws):
    """A depth-2 parent's lines all refuse (default [queue] max_depth 2, spec S3)."""
    _live_parent(ws, depth=2, body=PARENT_WITH_SUBTASKS + "\n")
    out = subtasks.expand("DemoRepo", "Parent_Directive.md", actor="devin")
    assert out["spawned"] == []
    assert all("depth cap" in line for line in out["refused"])
    assert not list((ws / "docs" / "directives").glob("Parent__*_Directive.md"))


def test_expand_on_a_missing_parent_reports(ws):
    out = subtasks.expand("DemoRepo", "Nobody_Directive.md", actor="devin")
    assert "could not read" in out["error"]


def test_expand_with_no_section_is_a_noop(ws):
    _live_parent(ws, body="# D\n")
    out = subtasks.expand("DemoRepo", "Parent_Directive.md", actor="devin")
    assert out == {"spawned": [], "matched": [], "refused": [], "malformed": []}


def test_expand_matches_a_child_spawned_without_the_tick(ws):
    """A run that spawned via create_directive and never rewrote the line:
    expansion ticks the line to the existing child instead of respawning."""
    parent = _live_parent(ws, body=PARENT_WITH_SUBTASKS + "\n")
    made = _spawn(ws, title="write tests for parser")   # Parent__1_piece_Directive.md
    assert made["file"] == "Parent__1_piece_Directive.md"
    out = subtasks.expand("DemoRepo", "Parent_Directive.md", actor="devin")
    assert out["matched"] == ["Parent__1_piece_Directive.md"], out
    assert made["file"] not in out["spawned"]
    text = parent.read_text(encoding="utf-8")
    assert "- [x] write tests for parser → Parent__1_piece_Directive.md" in text


def test_expand_matches_a_child_by_its_slug(ws):
    _live_parent(ws, body=PARENT_WITH_SUBTASKS + "\n")
    made = _spawn(ws, "write_tests_for_parser", title="something else")
    assert made["file"] == "Parent__1_write_tests_for_parser_Directive.md"
    out = subtasks.expand("DemoRepo", "Parent_Directive.md", actor="devin")
    assert out["matched"] == ["Parent__1_write_tests_for_parser_Directive.md"], out


# --- the reassembler's pure verdict (Queue_Fanout_Fanin) -------------------------


def test_fanin_waits_while_any_child_is_open():
    verdict = subtasks.fanin([("A__1_a_Directive.md", "Review", None),
                              ("A__2_b_Directive.md", "In progress", None)])
    assert verdict["state"] == "waiting"
    assert verdict["open"] == ["A__2_b_Directive.md"]


def test_fanin_settles_when_every_child_reported_back():
    verdict = subtasks.fanin([("A__1_a_Directive.md", "Review", None),
                              ("A__2_b_Directive.md", "Done", None),
                              ("A__3_c_Directive.md", "Superseded", None)])
    assert verdict["state"] == "settled"


def test_fanin_a_blocked_child_wins_over_open_and_settled():
    verdict = subtasks.fanin([("A__1_a_Directive.md", "Done", None),
                              ("A__2_b_Directive.md", "In progress", None),
                              ("A__3_c_Directive.md", "Blocked", "refused command X")])
    assert verdict["state"] == "blocked"
    assert verdict["blocked"] == [("A__3_c_Directive.md", "refused command X")]


def test_blocked_note_reads_the_newest_blocked_entry():
    log = ("2026-10-02 09:00 · t · Approved → In progress — dispatched",
           "2026-10-02 09:30 · t · In progress → Blocked — refused `rm`",
           "2026-10-02 10:00 · t · Blocked → Queued — auto-retry",
           "2026-10-02 10:30 · t · In progress → Blocked — died again")
    assert subtasks.blocked_note(log) == "died again"
    assert subtasks.blocked_note(()) is None


def test_fanin_blocked_only_the_reassemblers_own_block():
    own = _state_with_log("t · agentflow-tick · Review → Blocked — fan-in: child X blocked: y")
    other = _state_with_log("t · robert-claude · Review → Blocked — needs rework")
    none = _state_with_log("t · t · Approved → In progress — dispatched")
    assert subtasks.fanin_blocked(own)
    assert not subtasks.fanin_blocked(other)
    assert not subtasks.fanin_blocked(none)


def _state_with_log(*entries):
    return qb.QueueState(status="Blocked", log=entries)


def test_log_has_finds_the_fragment_or_not():
    state = _state_with_log("t · a · note one", "t · b · fan-in: all children settled (X.md)")
    assert subtasks.log_has(state, "fan-in: all children settled (X.md)")
    assert not subtasks.log_has(state, "fan-in: all children settled (Y.md)")
