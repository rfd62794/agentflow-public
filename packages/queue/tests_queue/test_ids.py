"""Agent ids: ULIDs minted at spawn, the env a child inherits, the agents.jsonl registry."""

from datetime import datetime, timezone

from directive_queue_mcp import ids


def test_ulids_are_26_crockford_chars_unique_and_sorted_in_the_order_made():
    made = [ids.new_id() for _ in range(2000)]
    assert all(ids.ULID_RE.match(i) for i in made)
    assert len(set(made)) == len(made)
    assert made == sorted(made)                                   # monotonic, even within 1 ms


def test_same_millisecond_ids_still_increase():
    a, b = ids.new_id(now_ms=4_102_444_800_000), ids.new_id(now_ms=4_102_444_800_000)
    assert a < b and a[:10] == b[:10]


def test_the_id_carries_its_time():
    agent_id = ids.new_id(now_ms=4_102_444_800_123)
    assert ids.id_time(agent_id) >= datetime(2100, 1, 1, tzinfo=timezone.utc)


def test_a_process_with_no_inherited_id_is_a_root():
    me = ids.current({}, actor="claude-cloud", work_id="session:x")
    assert me.is_root and me.actor == "claude-cloud" and me.work_id == "session:x"
    assert ids.ULID_RE.match(me.id)


def test_env_round_trip_down_three_levels_keeps_one_work_id():
    root = ids.current({}, actor="robert-claude-laptop", work_id="agentflow-x-directive")
    child_env = ids.child_env(root, actor="devin-laptop")
    child = ids.current(child_env)
    grandchild = ids.current(ids.child_env(child, actor="claude-subagent"))
    assert (child.parent_id, grandchild.parent_id) == (root.id, child.id)
    assert {root.work_id, child.work_id, grandchild.work_id} == {"agentflow-x-directive"}
    assert grandchild.actor == "claude-subagent" and not grandchild.is_root


def test_a_spawn_may_start_new_work():
    root = ids.current({}, actor="a", work_id="old")
    assert ids.current(ids.child_env(root, actor="b", work_id="new")).work_id == "new"


def test_a_malformed_inherited_id_is_not_trusted():
    me = ids.current({ids.ENV_ID: "not-a-ulid; rm -rf", ids.ENV_PARENT: "x"}, actor="a")
    assert me.is_root and me.id != "not-a-ulid; rm -rf"


def test_display_form():
    agent = ids.Agent("01J8ZQ0000000000000007K3QZP"[:26], actor="devin-laptop")
    assert agent.display == f"devin-laptop:{agent.id[-6:]}"


def test_registry_spawn_and_end_lines_and_a_three_level_tree(tmp_path):
    root = ids.current({}, actor="robert-claude-laptop", work_id="w")
    child = ids.as_agent(ids.child_env(root, actor="devin-laptop"))
    grand = ids.as_agent(ids.child_env(child, actor="claude-subagent"))
    other = ids.current({}, actor="tobor", work_id="elsewhere")
    for a, kind in ((root, "interactive"), (child, "dispatch"), (grand, "subagent"),
                    (other, "loop")):
        ids.record_spawn(tmp_path, a, kind=kind, install="personal-laptop")
    ids.record_end(tmp_path, child.id, exit="review")
    (tmp_path / ids.REGISTRY).open("a", encoding="utf-8").write("garbage\n")
    reg = ids.registry(tmp_path)
    assert reg[child.id]["exit"] == "review" and reg[child.id]["kind"] == "dispatch"
    assert "ended" not in reg[grand.id]
    assert [r["actor"] for r in ids.tree(tmp_path, "w")] == \
        ["robert-claude-laptop", "devin-laptop", "claude-subagent"]
