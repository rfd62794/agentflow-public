from datetime import datetime, timedelta

import pytest

from agentflow_budget import leases as leases_mod


def test_add_pending_then_read_shows_it(tmp_path):
    path = tmp_path / "agent-leases.json"
    now = datetime.now().astimezone()
    leases_mod.add_pending(path, now, session_id="s1", parent="controller",
                           parent_depth=0, model="sonnet")
    state = leases_mod.read(path, now)
    assert len(state["pending"]) == 1
    assert state["pending"][0]["session_id"] == "s1"
    assert state["pending"][0]["model"] == "sonnet"


def test_start_turns_oldest_matching_pending_into_a_lease(tmp_path):
    path = tmp_path / "agent-leases.json"
    now = datetime.now().astimezone()
    leases_mod.add_pending(path, now, session_id="s1", parent="controller",
                           parent_depth=0, model="sonnet")
    lease = leases_mod.start(path, now, session_id="s1", agent_id="a-1",
                             agent_type="general-purpose")
    assert lease is not None
    assert lease["id"] == "a-1"
    assert lease["depth"] == 1
    assert lease["model"] == "sonnet"
    state = leases_mod.read(path, now)
    assert state["pending"] == []
    assert "a-1" in state["leases"]


def test_start_picks_the_oldest_pending_for_session(tmp_path):
    path = tmp_path / "agent-leases.json"
    t1 = datetime.now().astimezone()
    leases_mod.add_pending(path, t1, session_id="s1", parent="controller",
                           parent_depth=0, model="sonnet")
    t2 = t1 + timedelta(seconds=5)
    leases_mod.add_pending(path, t2, session_id="s1", parent="controller",
                           parent_depth=0, model="haiku")
    lease = leases_mod.start(path, t2, session_id="s1", agent_id="a-1",
                             agent_type="general-purpose")
    assert lease["model"] == "sonnet"
    state = leases_mod.read(path, t2)
    assert len(state["pending"]) == 1
    assert state["pending"][0]["model"] == "haiku"


def test_start_with_no_matching_pending_returns_none(tmp_path):
    path = tmp_path / "agent-leases.json"
    now = datetime.now().astimezone()
    leases_mod.add_pending(path, now, session_id="s1", parent="controller",
                           parent_depth=0, model="sonnet")
    result = leases_mod.start(path, now, session_id="s2", agent_id="a-2",
                              agent_type="general-purpose")
    assert result is None
    state = leases_mod.read(path, now)
    assert "a-2" not in state["leases"]
    assert len(state["pending"]) == 1


def test_release_removes_a_lease(tmp_path):
    path = tmp_path / "agent-leases.json"
    now = datetime.now().astimezone()
    leases_mod.add_pending(path, now, session_id="s1", parent="controller",
                           parent_depth=0, model="sonnet")
    leases_mod.start(path, now, session_id="s1", agent_id="a-1",
                     agent_type="general-purpose")
    leases_mod.release(path, "a-1")
    state = leases_mod.read(path, now)
    assert "a-1" not in state["leases"]


def test_release_unknown_agent_id_is_no_op(tmp_path):
    path = tmp_path / "agent-leases.json"
    now = datetime.now().astimezone()
    leases_mod.add_pending(path, now, session_id="s1", parent="controller",
                           parent_depth=0, model="sonnet")
    leases_mod.start(path, now, session_id="s1", agent_id="a-1",
                     agent_type="general-purpose")
    leases_mod.release(path, "a-unknown")
    state = leases_mod.read(path, now)
    assert "a-1" in state["leases"]


def test_counts_sums_models(tmp_path):
    path = tmp_path / "agent-leases.json"
    now = datetime.now().astimezone()
    for i, model in enumerate(["sonnet", "sonnet", "haiku"]):
        leases_mod.add_pending(path, now, session_id=f"s{i}", parent="controller",
                               parent_depth=0, model=model)
        leases_mod.start(path, now, session_id=f"s{i}", agent_id=f"a-{i}",
                         agent_type="general-purpose")
    state = leases_mod.read(path, now)
    assert leases_mod.counts(state["leases"]) == {"sonnet": 2, "haiku": 1}


def test_stale_pending_is_dropped(tmp_path):
    path = tmp_path / "agent-leases.json"
    now = datetime.now().astimezone()
    stale = now - timedelta(minutes=leases_mod.PENDING_TTL_MINUTES + 1)
    leases_mod.add_pending(path, stale, session_id="s1", parent="controller",
                           parent_depth=0, model="sonnet")
    state = leases_mod.read(path, now)
    assert state["pending"] == []


def test_stale_lease_is_dropped(tmp_path):
    path = tmp_path / "agent-leases.json"
    now = datetime.now().astimezone()
    stale = now - timedelta(minutes=10)
    leases_mod.add_pending(path, stale, session_id="s1", parent="controller",
                           parent_depth=0, model="sonnet")
    leases_mod.start(path, stale, session_id="s1", agent_id="a-1",
                     agent_type="general-purpose")
    state = leases_mod.read(path, now, lease_ttl_minutes=5)
    assert "a-1" not in state["leases"]


def test_caller_lease_for_controller_and_unknown(tmp_path):
    leases = {"a-1": {"id": "a-1", "model": "sonnet", "depth": 1}}
    assert leases_mod.caller_lease(leases, None) is None
    assert leases_mod.caller_lease(leases, "unknown-id") is None
    assert leases_mod.caller_lease(leases, "a-1") == leases["a-1"]


def test_read_missing_file_returns_empty_state(tmp_path):
    path = tmp_path / "agent-leases.json"
    state = leases_mod.read(path, datetime.now().astimezone())
    assert state == {"pending": [], "leases": {}}


# ---- work_id tagging (Per_Directive_Cost_Directive.md, 2026-09-26) ------------------------

def test_untagged_spawn_behaves_exactly_as_before(tmp_path):
    """Backward compatible: every existing caller omits work_id and sees None throughout."""
    path = tmp_path / "agent-leases.json"
    now = datetime.now().astimezone()
    leases_mod.add_pending(path, now, session_id="s1", parent="controller",
                           parent_depth=0, model="sonnet")
    lease = leases_mod.start(path, now, session_id="s1", agent_id="a-1",
                             agent_type="general-purpose")
    assert lease["work_id"] is None
    leases_mod.release(path, "a-1")
    assert leases_mod.read_tags(path) == []            # untagged: nothing to persist


def test_a_tagged_spawn_carries_its_work_id_into_the_lease(tmp_path):
    path = tmp_path / "agent-leases.json"
    now = datetime.now().astimezone()
    leases_mod.add_pending(path, now, session_id="s1", parent="controller", parent_depth=0,
                           model="sonnet", work_id="agentflow-fix-the-thing")
    lease = leases_mod.start(path, now, session_id="s1", agent_id="a-1",
                             agent_type="general-purpose")
    assert lease["work_id"] == "agentflow-fix-the-thing"


def test_releasing_a_tagged_lease_appends_to_the_tags_ledger(tmp_path):
    path = tmp_path / "agent-leases.json"
    t0 = datetime.now().astimezone()
    leases_mod.add_pending(path, t0, session_id="s1", parent="controller", parent_depth=0,
                           model="haiku", work_id="agentflow-fix-the-thing")
    leases_mod.start(path, t0, session_id="s1", agent_id="a-1", agent_type="code-reviewer")
    t1 = t0 + timedelta(minutes=4)
    leases_mod.release(path, "a-1", now=t1)
    tags = leases_mod.read_tags(path)
    assert len(tags) == 1
    assert tags[0]["work_id"] == "agentflow-fix-the-thing"
    assert tags[0]["model"] == "haiku"
    assert tags[0]["label"] == "code-reviewer"
    assert tags[0]["started"] == t0.isoformat()
    assert tags[0]["ended"] == t1.isoformat()


def test_tags_ledger_lives_beside_the_leases_file(tmp_path):
    path = tmp_path / "agent-leases.json"
    assert leases_mod.tags_path(path) == tmp_path / "subagent-tags.jsonl"


def test_read_tags_missing_file_is_empty(tmp_path):
    assert leases_mod.read_tags(tmp_path / "agent-leases.json") == []


def test_release_of_an_unknown_agent_id_never_writes_a_tag(tmp_path):
    path = tmp_path / "agent-leases.json"
    now = datetime.now().astimezone()
    leases_mod.release(path, "never-existed", now=now)
    assert leases_mod.read_tags(path) == []


def test_prune_drops_expired_entries_from_the_file(tmp_path):
    """read() hides stale entries but never writes the filtered view back;
    prune() persists it - a crashed child's lease must not sit in
    agent-leases.json forever."""
    import json
    path = tmp_path / "agent-leases.json"
    now = datetime.now().astimezone()
    stale = now - timedelta(minutes=leases_mod.DEFAULT_LEASE_TTL_MINUTES + 5)
    path.write_text(json.dumps({
        "pending": [{"session_id": "old", "parent": "controller", "parent_depth": 0,
                     "model": "haiku", "ts": stale.isoformat()}],
        "leases": {"dead-1": {"id": "dead-1", "parent": "controller", "depth": 1,
                              "model": "sonnet", "session": "s-old",
                              "started": stale.isoformat()},
                   "live-1": {"id": "live-1", "parent": "controller", "depth": 1,
                              "model": "haiku", "session": "s-live",
                              "started": now.isoformat()}},
    }), encoding="utf-8")
    out = leases_mod.prune(path, now)
    assert out == {"dropped_pending": 1, "dropped_leases": 1}
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["pending"] == []
    assert list(data["leases"]) == ["live-1"]


def test_prune_is_a_no_op_on_a_clean_or_missing_file(tmp_path):
    path = tmp_path / "agent-leases.json"
    now = datetime.now().astimezone()
    assert leases_mod.prune(path, now) == {"dropped_pending": 0, "dropped_leases": 0}
    leases_mod.add_pending(path, now, session_id="s1", parent="controller",
                           parent_depth=0, model="sonnet")
    before = path.read_text(encoding="utf-8")
    assert leases_mod.prune(path, now) == {"dropped_pending": 0, "dropped_leases": 0}
    assert path.read_text(encoding="utf-8") == before
