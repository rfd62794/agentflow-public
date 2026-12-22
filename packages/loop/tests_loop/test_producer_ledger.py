"""producer-sent.json: identical (to, text) inside the window reads as already sent."""

import json

from agentflow_loop import producer_ledger


def test_producer_ledger_blocks_identical_text_for_24h(tmp_path):
    clock = [1_000_000.0]
    led = producer_ledger.SendLedger(tmp_path, now=lambda: clock[0])
    assert not led.seen("claude-cloud", "is #7 green?")
    led.remember("claude-cloud", "is #7 green?")
    assert led.seen("claude-cloud", "is #7 green?")
    assert not led.seen("claude-cloud", "is #8 green?")      # a different text is new
    assert not led.seen("devin-tower", "is #7 green?")       # and a different reader
    clock[0] += 86400 + 1                                    # a day and a second on
    assert not led.seen("claude-cloud", "is #7 green?")      # the window closed
    assert led.seen("claude-cloud", "is #7 green?", within_s=172800)
    # the file is the state: a second instance sees the same ledger
    fresh = producer_ledger.SendLedger(tmp_path, now=lambda: clock[0])
    assert fresh.seen("claude-cloud", "is #7 green?", within_s=172800)


def test_ledger_prunes_old_entries(tmp_path):
    clock = [0.0]
    led = producer_ledger.SendLedger(tmp_path, now=lambda: clock[0])
    led.remember("a", "old mail")
    led.remember("a", "older still")
    clock[0] = 8 * 86400.0                                   # past the 7-day prune
    led.remember("b", "new mail")
    data = json.loads((tmp_path / producer_ledger.NAME).read_text(encoding="utf-8"))
    assert len(data) == 1                                    # only the fresh entry stays
    assert not led.seen("a", "old mail")
