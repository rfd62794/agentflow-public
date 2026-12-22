"""judge_pin: stable item ids, the pinned-items file (first run writes it,
later runs judge exactly those ids and report vanished ones missing), and
the send-back reason capture from the queue log."""

import json

from agentflow_loop import judge_pin as jp

QUEUE = """\
# D{n}

<!-- queue:start -->
## Queue

| Field | Value |
|---|---|
| Status | Review |
| Branch | directive/d{n} |

**Status log**
- 2026-10-01 10:0{n} · dispatcher · Approved \u2192 In progress \u2014 dispatched devin on personal-laptop; lane=default; model=swe-2-high
- 2026-10-01 10:3{n} · devin \u00b7 In progress \u2192 Review \u2014 done
- 2026-10-01 11:0{n} · robert \u00b7 Review \u2192 Blocked \u2014 {note}
<!-- queue:end -->
"""


def _directive(ws, name, n=0, note="verify failed: 3 tests red"):
    path = ws / "AgentFlow" / "docs" / "directives" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(QUEUE.format(n=n, note=note), encoding="utf-8")


def _item(directive="D0.md", started="2026-10-01 10:00", label="accept"):
    return {"repo": "AgentFlow", "directive": directive, "started": started,
            "label": label, "log_tail": "t", "directive_head": "h",
            "skip": None}


def test_item_id_is_stable_and_keyed():
    a, b = _item(), _item()
    assert jp.item_id(a) == jp.item_id(b)
    assert len(jp.item_id(a)) == 12
    assert jp.item_id(_item(started="2026-10-02 10:00")) != jp.item_id(a)
    assert jp.item_id(_item(directive="Other.md")) != jp.item_id(a)


def test_first_call_writes_the_pin_and_replay_judges_exactly_those_ids(
        tmp_path):
    ws = tmp_path / "ws"
    pin = tmp_path / "pins" / "judge_pinned.json"
    items = [_item(directive=f"D{i}.md", started=f"2026-10-01 10:{i:02d}",
                   label="accept" if i % 2 else "sendback")
             for i in range(12)]
    for i in range(12):
        _directive(ws, f"D{i}.md", n=i % 10)
    selected, missing, hist, replayed = jp.choose(items, 30, pin_file=pin,
                                                  workspace=ws)
    assert not replayed and pin.exists() and len(selected) == 12
    data = json.loads(pin.read_text(encoding="utf-8"))
    stored_ids = {e["id"] for e in data["items"]}
    assert stored_ids == {jp.item_id(i) for i in items}
    assert all(e.get("sendback_reason") is not None for e in data["items"])

    # second call: a different candidate pool - one stored id vanished, a new
    # item appeared that must NOT be picked up
    pool = items[1:] + [_item(directive="New.md", started="2026-10-02 09:00")]
    selected2, missing2, hist2, replayed2 = jp.choose(
        pool, 30, pin_file=pin, workspace=ws)
    assert replayed2
    assert {jp.item_id(i) for i in selected2} == stored_ids - {
        jp.item_id(items[0])}
    assert [m["id"] for m in missing2] == [jp.item_id(items[0])]
    assert jp.item_id(pool[-1]) not in {jp.item_id(i) for i in selected2}


def test_sendback_detail_reads_the_transition_note_and_classes_it(tmp_path):
    ws = tmp_path / "ws"
    _directive(ws, "D0.md", note="stale base, requeued")
    item = _item(label="sendback")
    detail = jp.sendback_detail(ws, item)
    assert "stale base" in detail["sendback_reason"]
    assert detail["reason_class"] == "harness"


def test_sendback_detail_marks_verify_notes_and_skips_accepts(tmp_path):
    ws = tmp_path / "ws"
    _directive(ws, "D0.md", note="verify NOT SAFE: suite has failures")
    detail = jp.sendback_detail(ws, _item(label="sendback"))
    assert detail["reason_class"] == "verify"
    assert jp.sendback_detail(ws, _item(label="accept")) == {
        "sendback_reason": "", "reason_class": ""}


def test_reason_class_table_order_and_marker_stripping():
    assert jp.reason_class("process died, resume cap reached") == "harness"
    assert jp.reason_class("empty diff, no commits pushed") == "process"
    assert jp.reason_class("went off-scope, touched unrelated files") == "scope"
    assert jp.reason_class("dispatched devin on laptop") == "unknown"
    # the review step's send-back marker is transport: the findings classify
    assert jp.reason_class(
        "auto-retry 1/1: review NEEDS_CHANGES - missing file check") == "scope"
    assert jp.reason_class(
        "auto-retry 1/1: review NEEDS_CHANGES - tests failed in f.py") \
        == "verify"
