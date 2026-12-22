"""Human-signal ledger tests.

The directive's three behaviors: queue status writes classify into
sendback/accept/nudge (an agent's write produces none), free-lane outputs
classify into edit/discard carrying a distance never text, and a
source_id row beats the ramp joiner's time window.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from agentflow_loop import free_ramp_emit, free_ramp_joiners, human_signal, ledgers
from directive_queue_mcp import config as dq_config, store as dq_store


def _rows(state_dir):
    return ledgers.read(state_dir, "human-signal")[0]


@pytest.fixture
def signal_dir(tmp_path, monkeypatch):
    """config._state_dir points at tmp so the queue's post-write emit lands
    there; relay.announce is patched out like the queue's own tests do it."""
    state = tmp_path / "state"
    monkeypatch.setattr(dq_config, "_state_dir", lambda env=None: state)
    monkeypatch.setattr("directive_queue_mcp.relay.announce",
                        lambda kind, payload: {})
    return state


def test_queue_writes(signal_dir):
    """A human send-back, accept and non-gate nudge each produce one row of
    the right kind; an agent's status write produces none."""
    base = {"repo": "AgentFlow", "directive": "Foo_Directive.md"}
    dq_store._announce("status_changed",
                       {**base, "from": "Review", "to": "Blocked",
                        "actor": "robert-claude"})
    dq_store._announce("status_changed",
                       {**base, "from": "Review", "to": "Done",
                        "actor": "robert-claude"})
    dq_store._announce("status_changed",
                       {**base, "from": "Blocked", "to": "Queued",
                        "actor": "robert-claude"})
    dq_store._announce("status_changed",
                       {**base, "from": "Queued", "to": "Approved",
                        "actor": "robert-claude"})
    dq_store._announce("status_changed",
                       {**base, "from": "In progress", "to": "Review",
                        "actor": "devin-laptop"})
    rows = _rows(signal_dir)
    assert [r["kind"] for r in rows] == ["sendback", "accept", "nudge"]
    assert [r["detail"] for r in rows] == [
        "Review->Blocked", "Review->Done", "Blocked->Queued"]
    assert all(r["actor"] == "robert-claude" for r in rows)
    assert all(r["v"] == 1 and r["ts"] for r in rows)


def test_kind_guard(signal_dir):
    with pytest.raises(ValueError):
        human_signal.record(signal_dir, "made-up", repo="r", file="f",
                            actor="a", detail=0)
    assert _rows(signal_dir) == []


def test_free_lane_outputs(signal_dir):
    """An edited free-lane output produces `edit`, a discarded one `discard`;
    detail is a number or a short enum - never the draft, message or diff."""
    draft = "tighter body, same content"
    edited = human_signal.mail_outcome(
        signal_dir, repo="install", file="mail-draft", actor="robert-claude",
        source_id="mail-draft:d:h", sent=draft + " plus a PS",
        drafted=draft)
    assert edited["kind"] == "edit"
    assert isinstance(edited["detail"], (int, float))
    assert edited["source_id"] == "mail-draft:d:h"

    diverged = human_signal.mail_outcome(
        signal_dir, repo="install", file="mail-draft", actor="robert-claude",
        source_id="mail-draft:d:i", sent="an unrelated body entirely",
        drafted=draft)
    assert diverged["kind"] == "discard"
    assert isinstance(diverged["detail"], (int, float))

    unsent = human_signal.mail_outcome(
        signal_dir, repo="install", file="mail-draft", actor="robert-claude",
        source_id="mail-draft:d:j", sent=None, drafted=draft)
    assert unsent["kind"] == "discard" and unsent["detail"] == "unsent"

    same = human_signal.mail_outcome(
        signal_dir, repo="install", file="mail-draft", actor="robert-claude",
        source_id="mail-draft:d:k", sent=draft, drafted=draft)
    assert same is None                      # sent as drafted: no intervention

    rows = _rows(signal_dir)
    assert [r["kind"] for r in rows] == ["edit", "discard", "discard"]
    for row in rows:
        blob = json.dumps(row)
        assert draft not in blob and "plus a PS" not in blob
        assert "unrelated body" not in blob

    # The emit seam itself: one send, one row, source_id = the prediction id.
    settings = SimpleNamespace(state_dir=str(signal_dir), name="install",
                               free={"ramp": {"mail_min_lines": 2}})
    mid = free_ramp_emit.mail_send(
        settings, "line one\nline two\nline three", lambda out: "mid-1",
        ask=lambda kind, prompt, item: (True, "a short rewrite", {"model": "m"}))
    assert mid == "mid-1"
    rows = _rows(signal_dir)
    assert len(rows) == 4 and rows[-1]["kind"] == "discard"
    assert rows[-1]["source_id"].startswith("mail-draft:")
    assert rows[-1]["actor"].startswith("robert-claude")


def test_joiner_exact_key(signal_dir):
    """A human-signal row's source_id match wins over the time window."""
    now = datetime.now()
    stale_at = (now - timedelta(days=2)).isoformat()
    row = {"id": "mail-draft:2026-10-10:abc", "at": stale_at}
    ctx = SimpleNamespace(human_signals=[{
        "kind": "edit", "source_id": row["id"], "detail": 0.3}], now=now)
    # Stale past the window yet the exact-key edit verdict wins:
    assert free_ramp_joiners._join_mail_draft(row, ctx) == (
        "partial", "human-signal: edited before use")

    fresh_at = (now - timedelta(minutes=5)).isoformat()
    fresh = {"id": "mail-draft:2026-10-11:def", "at": fresh_at}
    ctx.human_signals = [{"kind": "discard", "source_id": fresh["id"]}]
    # Fresh inside the window; the exact-key discard still resolves it:
    assert free_ramp_joiners._join_mail_draft(fresh, ctx) == (
        "discarded", "human-signal: dropped unused")

    ctx.human_signals = [{"kind": "edit", "source_id": "mail-draft:other:x"}]
    # No exact-key match -> the window's verdict stands:
    assert free_ramp_joiners._join_mail_draft(row, ctx) == (
        "discarded", "no send inside the window")
    assert free_ramp_joiners._join_mail_draft(fresh, ctx) is None
