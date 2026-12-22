"""Core_Merge_Closes_Row WP1, queue side: `agentflow-core` through the real service.

The core actor gets the gate's verdict, never a bypass: the merged-evidence
chain, protected and excluded repos all still decide. And the name cannot be
presented - not from DQ_ACTOR / AGENTFLOW_AGENT, not from an MCP registration.
Temp repos only (the shared `ws` fixture); no real queue row is touched.
"""

import pytest

from directive_queue_mcp import config, entity_tokens, service, store
from directive_queue_mcp import queue_block as qb
from tests_queue.test_service import _directive_on_branch, ws  # noqa: F401 - fixture

H = "a" * 40
M = "b" * 40
NOTE = (f"merge-gate: pr=#7 head={H} merge={M} "
        "evidence=/s/merge_log.jsonl@2026-12-03T10:00:00-05:00; path=merge; closed by agentflow-core")
ROW = "Phase_1_Directive.md"


def close(**kw):
    kw.setdefault("note", NOTE)
    return service.mark_done("DemoRepo", ROW, actor=qb.CORE_ACTOR, **kw)


def test_mark_done_core_actor_closes_merged_branch_with_gate_note(ws):
    repo, _ = ws
    path = _directive_on_branch(repo, "Review", merged=True)
    out = close()
    assert out.get("status") == "Done", out
    entry = store.read_state(path).log[-1]
    assert "agentflow-core · Review → Done" in entry
    assert "(delegated)" not in entry                       # not a carried stamp
    assert f"head={H} merge={M} evidence=/s/merge_log.jsonl@" in entry
    assert "note: merge-gate:" in entry


def test_mark_done_core_actor_still_refused_on_unmerged_branch(ws):
    """The merged-evidence chain decides, not the actor."""
    repo, _ = ws
    path = _directive_on_branch(repo, "Review", merged=False)
    out = close()
    assert "not merged" in out["error"], out
    assert store.read_state(path).status == "Review"


@pytest.mark.parametrize("note", ["", "done: merged", f"merge-gate: pr=#7 head={H}",
                                  f"see merge-gate: pr=#7 head={H} merge={M} evidence=x"])
def test_mark_done_core_actor_refused_without_gate_note(ws, note):
    repo, _ = ws
    path = _directive_on_branch(repo, "Review", merged=True)
    out = close(note=note)
    assert "Robert's call" in out["error"], out
    assert store.read_state(path).status == "Review"


@pytest.mark.parametrize("status", ["Blocked", "Queued", "Draft", "In progress"])
def test_mark_done_core_actor_only_closes_review_rows(ws, status):
    repo, _ = ws
    path = _directive_on_branch(repo, status, merged=True)
    out = close()
    assert "error" in out and "Review rows only" in out["error"], out
    assert store.read_state(path).status == status


def test_mark_done_core_actor_refused_on_protected_and_excluded_repo(ws, monkeypatch):
    repo, _ = ws
    path = _directive_on_branch(repo, "Review", merged=True)
    monkeypatch.setattr(config, "PROTECTED_REPOS", frozenset({"DemoRepo"}))
    out = close()
    assert "protected" in out["error"], out
    assert store.read_state(path).status == "Review"
    monkeypatch.setattr(config, "PROTECTED_REPOS", frozenset())
    monkeypatch.setattr(config, "exclude_repos", lambda env=None: ("DemoRepo",))
    out = close()
    assert "exclusion" in out["error"] or "excluded" in out["error"], out
    assert store.read_state(path).status == "Review"


def test_mark_done_core_actor_refused_over_open_children(ws, monkeypatch):
    repo, _ = ws
    _directive_on_branch(repo, "Review", merged=True)
    monkeypatch.setattr(service, "_open_children", lambda info: ["Child_Directive.md"])
    out = close()
    assert "open child" in out["error"], out


def test_cli_actor_refuses_reserved_core_name_from_env():
    for env in ({"DQ_ACTOR": qb.CORE_ACTOR}, {"AGENTFLOW_AGENT": qb.CORE_ACTOR},
                {"DQ_ACTOR": qb.CORE_ACTOR, "AGENTFLOW_DISPATCHED": "1"}):
        assert service.cli_actor(env) == "unknown", env
    assert service.cli_actor({"DQ_ACTOR": "robert-claude"}) != "unknown"


def test_a_session_presenting_the_core_name_cannot_close_a_row(ws, monkeypatch):
    """DQ_ACTOR=agentflow-core through the MCP tool's own actor resolution."""
    repo, _ = ws
    path = _directive_on_branch(repo, "Review", merged=True)
    monkeypatch.setenv("DQ_ACTOR", qb.CORE_ACTOR)
    assert service.current_actor() == "unknown"
    out = service.mark_done("DemoRepo", ROW, note=NOTE)
    assert "Robert's call" in out["error"], out
    assert store.read_state(path).status == "Review"


def test_mcp_registration_refuses_core_name(tmp_path):
    for role in entity_tokens.ROLES:
        with pytest.raises(entity_tokens.EntityTokenError, match="reserved"):
            entity_tokens.enroll(tmp_path / role, "someone", role, actor=qb.CORE_ACTOR)
        assert entity_tokens.list_entities(tmp_path / role) == []


def test_a_hand_edited_registry_row_naming_the_core_actor_fails_closed(tmp_path):
    token = entity_tokens.enroll(tmp_path, "someone", "worker")
    registry = entity_tokens._load(tmp_path)
    for rec in registry.values():
        rec["actor"] = qb.CORE_ACTOR
    entity_tokens._save(tmp_path, registry)
    assert entity_tokens.resolve(tmp_path, token) is None


def test_mark_done_expected_status_refuses_a_moved_row_and_writes_nothing(ws):
    """Queue_Pickup_Janitor WP3: the janitor's close names the status it saw."""
    repo, _ = ws
    path = _directive_on_branch(repo, "Review", merged=True)
    before = path.read_text(encoding="utf-8")
    out = close(expected_status="Queued")
    assert out == {"error": "status moved: expected Queued, it is Review"}
    assert path.read_text(encoding="utf-8") == before
    assert close(expected_status="Review").get("status") == "Done"
