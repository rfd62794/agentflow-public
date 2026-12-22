"""The catchup marker + summary (Since_You_Looked_Catchup): per-surface
markers move ONLY through mark_seen, summaries group the events ledger in
display order with bounded drill-down, and the news hook is the one ambient
call that moves the cli marker."""

import io
import json
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from agentflow_loop import catchup, events, ledgers

NOW = datetime(2026, 10, 11, 12, 0, 0).astimezone()


def _ev(state_dir, kind, ref="#1", text="b", cause="", repo="R", i=0,
        base=None):
    at = (base or NOW) + timedelta(seconds=i)
    return ledgers.append(state_dir, "events",
                          {"kind": kind, "repo": repo, "ref": ref,
                           "text": text, "cause": cause},
                          now=at.isoformat(timespec="seconds"))


def test_marker_defaults_to_24h_and_moves_only_in_mark_seen(tmp_path):
    seen = catchup.last_seen(tmp_path, "cli", NOW)
    assert seen == (NOW - timedelta(hours=24)).isoformat(timespec="seconds")
    catchup.mark_seen(tmp_path, "cli", NOW)
    assert catchup.last_seen(tmp_path, "cli") == NOW.isoformat(timespec="seconds")
    with pytest.raises(ValueError):
        catchup.mark_seen(tmp_path, "watch")


def test_render_summary_drilldown_heartbeat_never_move_the_marker(tmp_path):
    catchup.mark_seen(tmp_path, "cli", NOW - timedelta(hours=1))
    _ev(tmp_path, "merged", i=5)
    before = (tmp_path / "catchup-seen.json").read_bytes()
    catchup.render(catchup.summary(tmp_path, "cli", NOW))
    catchup.drilldown(tmp_path, "cli", "merged")
    catchup.heartbeat(tmp_path, NOW)
    assert (tmp_path / "catchup-seen.json").read_bytes() == before


def test_surfaces_are_independent(tmp_path):
    _ev(tmp_path, "merged", ref="#1", i=0, base=NOW - timedelta(days=2))
    _ev(tmp_path, "merged", ref="#2", i=0, base=NOW - timedelta(minutes=3))
    catchup.mark_seen(tmp_path, "cli", NOW - timedelta(days=3))
    catchup.mark_seen(tmp_path, "phone", NOW - timedelta(minutes=10))
    assert catchup.summary(tmp_path, "cli", NOW)["total"] == 2
    assert catchup.summary(tmp_path, "phone", NOW)["total"] == 1
    catchup.mark_seen(tmp_path, "cli", NOW)
    assert catchup.last_seen(tmp_path, "phone") == \
        (NOW - timedelta(minutes=10)).isoformat(timespec="seconds")


def test_headline_groups_counts_and_causes(tmp_path):
    catchup.mark_seen(tmp_path, "cli", NOW - timedelta(days=1))
    _ev(tmp_path, "escalated", ref="D.md", i=0)
    _ev(tmp_path, "run-died", cause="usage-limit", i=1)
    _ev(tmp_path, "run-died", cause="test-red", i=2)
    _ev(tmp_path, "run-died", cause="usage-limit", i=3)
    _ev(tmp_path, "merged", ref="#9", i=4)
    _ev(tmp_path, "verified-green", ref="#9", i=5)
    out = catchup.render(catchup.summary(tmp_path, "cli", NOW))
    headline = out.splitlines()[0]
    assert "1 escalation waiting on you" in headline
    assert "3 runs died (usage-limit x2, test-red x1)" in headline
    assert "1 merged" in headline and "1 verified green" in headline
    assert (headline.index("escalation") < headline.index("died")
            < headline.index("merged"))
    # drill lines show newest first, bounded with the --kind pointer
    assert "agentflow catchup --kind" not in out or "+1 more" in out


def test_long_gap_5000_events_is_bounded(tmp_path):
    catchup.mark_seen(tmp_path, "cli", NOW - timedelta(days=3))
    for i in range(5000):
        ledgers.append(tmp_path, "events",
                       {"kind": events.KINDS[i % 7], "repo": "R",
                        "ref": f"#{i}", "text": "b", "cause": f"c{i % 3}"},
                       now=(NOW - timedelta(days=3)
                            + timedelta(seconds=i)).isoformat(timespec="seconds"))
    out = catchup.render(catchup.summary(tmp_path, "cli", NOW))
    lines = out.splitlines()
    assert len(lines) <= 14
    # i=0 (a merged event) sits exactly on the marker - strictly-after drops it
    assert "714 merged" in lines[0] and "714 runs died" in lines[0]
    assert "c0 x238" in lines[0] and "715 verified green" in lines[0]
    assert lines[-1].startswith("  +") and "more events in" in lines[-1]


def test_escalation_waits_until_a_decided_with_same_ref(tmp_path):
    catchup.mark_seen(tmp_path, "cli", NOW - timedelta(days=1))
    base = NOW - timedelta(minutes=30)
    _ev(tmp_path, "escalated", ref="PR-1", i=0, base=base)
    _ev(tmp_path, "escalated", ref="PR-2", i=1, base=base)
    _ev(tmp_path, "decided", ref="PR-1", i=2, base=base)
    s = catchup.summary(tmp_path, "cli", NOW)
    assert [r["ref"] for r in s["groups"]["escalated"]] == ["PR-2"]
    assert len(s["groups"]["decided"]) == 1
    # an earlier decided must not clear a LATER escalation on the same ref
    _ev(tmp_path, "escalated", ref="PR-1", i=3, base=base)
    s = catchup.summary(tmp_path, "cli", NOW)
    assert [r["ref"] for r in s["groups"]["escalated"]] == ["PR-2", "PR-1"]


def test_empty_window_is_one_line(tmp_path):
    catchup.mark_seen(tmp_path, "cli", NOW - timedelta(hours=1))
    out = catchup.render(catchup.summary(tmp_path, "cli", NOW))
    assert out == "nothing since 11:00" and len(out.splitlines()) == 1


def test_heartbeat_pile_unknown_prints_question_mark(tmp_path):
    catchup.mark_seen(tmp_path, "cli", NOW)
    assert catchup.heartbeat(tmp_path, NOW) == "alive 12:00, nothing changed, pile ?"
    (tmp_path / "beat-digest.json").write_text(
        json.dumps({"review_rows": ["a", "b", "c"]}), encoding="utf-8")
    _ev(tmp_path, "merged", i=5)
    line = catchup.heartbeat(tmp_path, NOW)
    assert line == "alive 12:00, 1 new since 12:00, pile 3"


def test_news_hook_moves_cli_marker_and_failure_is_silent(tmp_path, monkeypatch):
    from agentflow_loop import config, news
    from agentflow_loop.cli_commands import news as news_cmd
    settings = SimpleNamespace(state_dir=tmp_path)
    monkeypatch.setattr(config, "load", lambda: settings)
    monkeypatch.setattr(news, "fetch_if_stale", lambda *a, **k: None)
    monkeypatch.setattr(news, "for_session", lambda *a, **k: [])
    monkeypatch.setattr(sys, "stdin",
                        io.StringIO(json.dumps({"session_id": "s1"})))
    assert news_cmd._news(True) == 0
    marker = json.loads((tmp_path / "catchup-seen.json").read_text())
    assert marker["cli"] and "phone" not in marker
    before = (tmp_path / "catchup-seen.json").read_bytes()

    def boom(*a, **k):
        raise RuntimeError("state gone")
    monkeypatch.setattr(catchup, "mark_seen", boom)
    assert news_cmd._news(True) == 0                        # fail-silent
    assert (tmp_path / "catchup-seen.json").read_bytes() == before
