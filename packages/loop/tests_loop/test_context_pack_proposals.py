"""Proposals and handoff stores (spec 7/9): append-only, supersede-by-new-line,
status derived on read, dedup by normalised-text hash, expiry, and the
brief/receipt roundtrip."""

from __future__ import annotations

import json

from agentflow_loop.context_pack import handoff_store, proposals

from .test_context_pack_builder import Clock, _req, _sources
from agentflow_loop.context_pack import builder
from agentflow_loop.context_pack.types import Item

NOW_ISO = "2026-10-03T19:00:00+00:00"


def _lines(path):
    return [json.loads(l) for l in
            path.read_text(encoding="utf-8").splitlines()]


def test_append_only_and_supersede(tmp_path):
    clock = Clock()
    a, ref = proposals.propose(tmp_path, scope="shared", text="lesson one",
                               source="t", clock=clock)
    assert ref is None and a.id
    path = tmp_path / "context" / "proposals.jsonl"
    before = _lines(path)
    b, ref = proposals.propose(tmp_path, scope="shared", text="lesson one v2",
                               source="t", supersedes=a.id, clock=clock)
    assert ref is None
    after = _lines(path)
    # append-only: the old line is still there, byte-identical, plus the new one
    assert after[:1] == before and len(after) == 2
    assert after[1]["supersedes"] == a.id
    live = {p.id: p.status for p in proposals.live(tmp_path, now_iso=NOW_ISO)}
    assert live[a.id] == "superseded" and live[b.id] == "proposed"


def test_dedup_and_expiry(tmp_path):
    clock = Clock()
    a, ref = proposals.propose(tmp_path, scope="shared", text="same lesson",
                               source="t", clock=clock)
    assert ref is None
    # normalised-text hash: same words, different spacing/case -> duplicate
    dup, ref = proposals.propose(tmp_path, scope="shared",
                                 text="  SAME   lesson ", source="t",
                                 clock=clock)
    assert dup is None and "duplicate" in ref
    # an expired item leaves the live view and is omitted + flagged in a pack
    old, _ = proposals.propose(
        tmp_path, scope="shared", text="stale lesson", source="t",
        expires_at="2026-10-01T00:00:00+00:00", clock=clock)
    statuses = {p.id: p.status for p in
                proposals.live(tmp_path, now_iso=NOW_ISO)}
    assert statuses[old.id] == "expired"
    items = proposals.as_items(tmp_path, now_iso=NOW_ISO)
    assert old.id not in [i.id for i in items]

    mem = [Item(id=old.id, kind="memory", text="stale", source="t",
                written_at=NOW_ISO, scope="shared",
                expires_at="2026-10-01T00:00:00+00:00")]
    pack = builder.build_pack(_req(), _sources(memory=mem))
    mem_section = next(s for s in pack.sections if s.name == "memory")
    assert old.id not in [i.id for i in mem_section.items]
    assert pack.staleness["expired"] == [old.id]


def test_brief_and_receipt_roundtrip(tmp_path):
    clock = Clock()
    brief = handoff_store.write_brief(
        tmp_path, "devin", text="was on the pack directive",
        install="laptop", cursor=42, open_items=("pack",), clock=clock)
    got = handoff_store.last_brief(tmp_path, "devin")
    assert got == brief
    assert handoff_store.last_brief(tmp_path, "nobody") is None

    receipt = handoff_store.ack(tmp_path, "devin", "abc123", 42, clock=clock)
    rows = _lines(tmp_path / "context" / "receipts.jsonl")
    assert rows == [{"agent": "devin", "pack_hash": "abc123",
                     "cursor": 42, "ts": receipt.ts}]


def test_emit_seam_sends_context_ack_when_wired(tmp_path):
    sent = []
    handoff_store.ack(tmp_path, "devin", "h", 1, clock=Clock(), emit=sent.append)
    assert sent == [{"kind": "context.ack", "agent": "devin",
                     "pack_hash": "h", "cursor": 1}]


def test_size_cap_and_empty(tmp_path):
    big, ref = proposals.propose(tmp_path, scope="shared",
                                 text="x" * 5000, source="t", clock=Clock())
    assert big is None and "cap" in ref
    empty, ref = proposals.propose(tmp_path, scope="shared", text="   ",
                                   source="t", clock=Clock())
    assert empty is None and "empty" in ref
