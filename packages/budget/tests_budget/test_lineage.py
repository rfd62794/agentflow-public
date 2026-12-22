"""Usage-row lineage (Agent_Totals_Lineage_Directive): synthetic transcripts and dispatch
records under tmp_path only - never real transcripts."""

import json
from datetime import datetime, timedelta

import pytest

from agentflow_budget import claude, lineage

T0 = datetime(2026, 9, 23, 10, 0).astimezone()
SINCE = T0 - timedelta(days=1)


def line(ts, msg_id, session, **extra):
    obj = {"type": "assistant", "timestamp": ts.isoformat(), "sessionId": session,
           "message": {"id": msg_id, "model": "claude-sonnet-4",
                       "usage": {"input_tokens": 10, "output_tokens": 5}}}
    obj.update(extra)
    return json.dumps(obj) + "\n"


def write(path, *lines):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(lines), encoding="utf-8")
    return path


def rows_by_id(state):
    return {r["msg_id"]: r for r in state["usages"]}


# ---- Claude ------------------------------------------------------------------------------

def test_layout_reads_project_and_parent_from_the_path(tmp_path):
    root = tmp_path / "projects"
    assert lineage.claude_layout(root / "P" / "s1.jsonl", root) == ("P", "")
    assert lineage.claude_layout(root / "P" / "agent-a1.jsonl", root) == ("P", "")
    assert lineage.claude_layout(root / "P" / "parent-uuid" / "subagents" / "agent-a1.jsonl",
                                 root) == ("P", "parent-uuid")


def test_a_nested_subagent_is_linked_to_its_session_and_charges_its_work(tmp_path):
    root = tmp_path / "projects"
    write(root / "C--work-Repo" / "sess-1.jsonl", line(T0, "m1", "sess-1"))
    write(root / "C--work-Repo" / "sess-1" / "subagents" / "agent-a1.jsonl",
          line(T0 + timedelta(minutes=1), "m2", "sess-1", isSidechain=True))
    state = {}
    claude.scan([root], state, SINCE)
    rows = rows_by_id(state)
    parent, child = rows["m1"], rows["m2"]
    assert parent["source"] == child["source"] == "claude"
    assert (parent["parent_id"], parent["work_id"]) == ("", "session:sess-1")
    assert child["kind"] == "subagent" and child["project"] == "C--work-Repo"   # not "subagents"
    assert (child["parent_id"], child["parent_confidence"]) == ("sess-1", "linked")
    assert child["work_id"] == "session:sess-1"


def test_dispatched_work_and_its_subagents_charge_the_directive_slug(tmp_path):
    root = tmp_path / "projects"
    proj = "C--GitHub--worktrees-AgentFlow--agentflow-queue-gates-directive"
    write(root / proj / "run.jsonl", line(T0, "m1", "run", entrypoint="sdk-cli",
                                          permissionMode="bypassPermissions"))
    write(root / proj / "run" / "subagents" / "agent-x.jsonl",
          line(T0, "m2", "run", isSidechain=True))
    state = {}
    claude.scan([root], state, SINCE)
    rows = rows_by_id(state)
    assert rows["m1"]["kind"] == "dispatched"
    assert rows["m1"]["work_id"] == rows["m2"]["work_id"] == "agentflow-queue-gates-directive"
    assert rows["m2"]["parent_id"] == "run"


def test_a_loop_wake_buckets_by_install_and_task(tmp_path):
    root = tmp_path / "projects"
    write(root / "P" / "w.jsonl", line(T0, "m1", "w", scheduledTaskId="pulse"))
    state = {}
    claude.scan([root], state, SINCE, install="personal-laptop")
    assert rows_by_id(state)["m1"]["work_id"] == "loop:personal-laptop:pulse"


def test_a_legacy_flat_subagent_is_inferred_from_the_one_overlapping_session(tmp_path):
    root = tmp_path / "projects"
    write(root / "P" / "sess-1.jsonl", line(T0, "m1", "sess-1"),
          line(T0 + timedelta(minutes=30), "m2", "sess-1"))
    write(root / "P" / "agent-old.jsonl", line(T0 + timedelta(minutes=12), "m3", "agent-old"))
    state = {}
    new, _ = claude.scan([root], state, SINCE)
    row = rows_by_id(state)["m3"]
    assert (row["parent_id"], row["parent_confidence"], row["work_id"]) == \
        ("sess-1", "inferred", "session:sess-1")
    returned = {u.msg_id: u for u in new}["m3"]                      # the returned rows agree
    assert (returned.parent_id, returned.parent_confidence) == ("sess-1", "inferred")


def test_an_ambiguous_or_orphan_flat_subagent_is_never_guessed(tmp_path):
    root = tmp_path / "projects"
    write(root / "P" / "a.jsonl", line(T0, "m1", "a"))
    write(root / "P" / "b.jsonl", line(T0 + timedelta(minutes=2), "m2", "b"))
    write(root / "P" / "agent-amb.jsonl", line(T0 + timedelta(minutes=1), "m3", "agent-amb"))
    write(root / "Q" / "agent-orphan.jsonl", line(T0, "m4", "agent-orphan"))
    state = {}
    claude.scan([root], state, SINCE)
    rows = rows_by_id(state)
    for mid in ("m3", "m4"):
        assert (rows[mid]["parent_id"], rows[mid]["parent_confidence"]) == ("", "")
        assert rows[mid]["units"] > 0                                 # still counted


def test_v3_fields_round_trip_through_state_rows(tmp_path):
    root = tmp_path / "projects"
    write(root / "P" / "s" / "subagents" / "agent-z.jsonl", line(T0, "m1", "s", isSidechain=True))
    state = {}
    claude.scan([root], state, SINCE)
    u = claude.usage_from_row(state["usages"][0])
    assert (u.source, u.parent_id, u.work_id, u.parent_confidence) == \
        ("claude", "s", "session:s", "linked")


# ---- Devin -------------------------------------------------------------------------------

LOG = [
    "- 2026-09-23 09:00 · devin-overseer · none → Queued — drafted",
    "- 2026-09-23 09:30 · devin-overseer (delegated) · Queued → Approved",
    "- 2026-09-23 09:31 · dispatcher · Approved → In progress — dispatched devin",
    "- 2026-09-23 11:00 · agentflow-tick · Blocked → Queued — auto-retry",
    "- 2026-09-23 11:05 · robert-claude-laptop · Queued → Approved",
]


def test_a_devin_run_is_parented_to_its_approver_and_charges_the_directive():
    first = lineage.devin({"repo": "AgentFlow", "file": "Queue_Gates_Directive.md",
                           "started": "2026-09-23T09:31:10"}, LOG)
    assert (first.parent_id, first.parent_confidence, first.source) == \
        ("devin-overseer", "linked", "devin")
    assert first.work_id == "agentflow-queue-gates-directive"
    retry = lineage.devin({"repo": "AgentFlow", "file": "Queue_Gates_Directive.md",
                           "started": "2026-09-23T11:06:00"}, LOG)
    assert retry.parent_id == "robert-claude-laptop"                  # the latest approval


def test_a_devin_run_with_no_recorded_approval_stays_top_level():
    lin = lineage.devin({"repo": "AgentFlow", "file": "X.md", "started": "2026-09-23T08:00:00"},
                        LOG)
    assert (lin.parent_id, lin.parent_confidence) == ("", "")
    assert lin.work_id == "agentflow-x"


@pytest.mark.parametrize("repo,filename", [
    ("AgentFlow", "Queue_Gates_Directive.md"),
    ("RFD_Model_Router", "Model_Router_Audit_Directive.md"),
    ("AgentFlow", "A_Very_Long_Directive_Name_That_Goes_Past_Forty_Characters_Directive.md"),
])
def test_directive_slug_matches_the_queue_branch_name(repo, filename):
    from directive_queue_mcp import worktree
    assert "directive/" + lineage.directive_slug(repo, filename) == worktree.branch_name(repo, filename)


# ---- OpenClaw ----------------------------------------------------------------------------

def test_a_specialist_call_parents_to_tobor_and_follows_the_requesters_work():
    assert lineage.openclaw(requester_work_id="agentflow-x-directive", job_id="j1") == \
        lineage.Lineage("tobor", "agentflow-x-directive", "openclaw", "linked")
    assert lineage.openclaw(job_id="j1").work_id == "job:j1"
    assert lineage.openclaw(tobor_session="t9").work_id == "session:t9"


def test_a_nested_subagent_row_names_its_transcript_so_siblings_stay_apart(tmp_path):
    root = tmp_path / "projects"
    write(root / "P" / "s.jsonl", line(T0, "m0", "s"))
    write(root / "P" / "s" / "subagents" / "agent-a1.jsonl", line(T0, "m1", "s", isSidechain=True))
    write(root / "P" / "s" / "subagents" / "agent-b2.jsonl", line(T0, "m2", "s", isSidechain=True))
    state = {}
    claude.scan([root], state, SINCE)
    rows = rows_by_id(state)
    assert (rows["m1"]["agent"], rows["m2"]["agent"]) == ("agent-a1", "agent-b2")
    assert "agent" not in rows["m0"]                                  # a session is itself
