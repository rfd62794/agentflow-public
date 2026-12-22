"""lane.evaluate: every gate, all reasons collected, fail-closed meters (spec 3.2)."""

import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop.cloud_agents import lane, ledger, meters
from agentflow_loop.cloud_agents.meters import Reading
from agentflow_loop.cloud_agents.settings import (ClaudeCaps, CloudSettings,
                                                  DevinCaps)

NOW = datetime(2026, 10, 11, 12, 0, 0).astimezone()


def _cfg(**over):
    base = dict(enabled=True, dry_run=True,
                devin=DevinCaps(max_concurrent=2, max_per_day=10,
                                max_quota_pct=60),
                claude=ClaudeCaps(max_concurrent=2, max_per_day=10,
                                  max_window_pct=60, reserve_pct=25,
                                  mode="routine"))
    base.update(over)
    return CloudSettings(**base)


def _seams(**over):
    base = dict(now=lambda: NOW,
                kill_file_exists=lambda: False,
                rows=lambda: [],
                devin_reading=lambda: Reading(
                    True, {"daily_pct": 31, "weekly_pct": 12, "overage_usd": 0}, ""),
                claude_reading=lambda: Reading(
                    True, {"five_hour_pct": 44, "seven_day_pct": 20}, ""))
    base.update(over)
    return SimpleNamespace(**base)


def test_disabled_launches_nothing():
    v = lane.evaluate("devin", _cfg(enabled=False), _seams())
    assert v.allow is False and "cloud agents off" in v.reasons


def test_unreadable_meter_fails_closed(tmp_path):
    cfg = _cfg()
    settings = SimpleNamespace(state_dir=tmp_path, dispatch_logs=tmp_path)
    # 1. devin-usage.jsonl absent
    assert not meters.devin_reading(settings, NOW).available
    # 2. newest snapshot older than FRESH_AFTER (30 min)
    old = (NOW - timedelta(hours=2)).isoformat()
    (tmp_path / "devin-usage.jsonl").write_text(
        json.dumps({"ts": old, "daily_pct": 10, "weekly_pct": 5}) + "\n",
        encoding="utf-8")
    assert not meters.devin_reading(settings, NOW).available

    def dead(*_a, **_k):
        raise RuntimeError("budget picture down")
    # 3. the Claude budget picture raising
    assert not meters.claude_reading(settings, NOW, current=dead).available
    # and each becomes a hold, never an allow
    seams = _seams(devin_reading=lambda: meters.devin_reading(settings, NOW),
                   claude_reading=lambda: meters.claude_reading(
                       settings, NOW, current=dead))
    v = lane.evaluate("devin", cfg, seams)
    assert not v.allow and any("meter unreadable" in r for r in v.reasons)
    v = lane.evaluate("claude", cfg, seams)
    assert not v.allow and any("meter unreadable" in r for r in v.reasons)
    # a meter seam that raises is the same unreadable meter, not a crash
    boom = _seams(devin_reading=lambda: (_ for _ in ()).throw(RuntimeError("x")))
    v = lane.evaluate("devin", cfg, boom)
    assert not v.allow and any("meter unreadable" in r for r in v.reasons)


def test_quota_over_ceiling_holds_row():
    seams = _seams(devin_reading=lambda: Reading(
        True, {"daily_pct": 61, "weekly_pct": 12, "overage_usd": 0}, ""))
    v = lane.evaluate("devin", _cfg(), seams)
    assert not v.allow
    assert any("devin quota" in r and ">= ceiling" in r for r in v.reasons)


def test_overage_refused_when_not_allowed():
    seams = _seams(devin_reading=lambda: Reading(
        True, {"daily_pct": 10, "weekly_pct": 5, "overage_usd": 0.5}, ""))
    v = lane.evaluate("devin", _cfg(), seams)
    assert not v.allow and "devin overage in use" in v.reasons
    allowed = _cfg(devin=DevinCaps(max_concurrent=2, max_per_day=10,
                                 max_quota_pct=60, allow_overage=True))
    assert "devin overage in use" not in lane.evaluate("devin", allowed,
                                                     seams).reasons


def test_concurrency_and_daily_caps():
    cfg = _cfg()
    two_live = [{"where": "cloud-devin", "started": NOW.isoformat(),
                 "final_status": ""} for _ in range(2)]
    v = lane.evaluate("devin", cfg, _seams(rows=lambda: two_live))
    assert not v.allow and "devin live 2/2" in v.reasons
    ten_today = [{"where": "cloud-devin", "started": NOW.isoformat(),
                  "final_status": "done"} for _ in range(10)]
    v = lane.evaluate("devin", cfg, _seams(rows=lambda: ten_today))
    assert not v.allow and "devin daily cap 10/10" in v.reasons
    yesterday = [{"where": "cloud-devin",
                  "started": (NOW - timedelta(days=1)).isoformat(),
                  "final_status": "done"} for _ in range(10)]
    assert not any("daily cap" in r for r in lane.evaluate(
        "devin", cfg, _seams(rows=lambda: yesterday)).reasons)


def test_interactive_reserve_holds():
    cfg = _cfg(claude=ClaudeCaps(max_concurrent=2, max_per_day=10,
                                 max_window_pct=90, reserve_pct=25,
                                 mode="routine"))
    seams = _seams(claude_reading=lambda: Reading(
        True, {"five_hour_pct": 76, "seven_day_pct": 20}, ""))
    v = lane.evaluate("claude", cfg, seams)
    assert not v.allow and "interactive reserve" in v.reasons


def test_kill_file_halts_and_spares_running():
    running = [{"where": "cloud-devin", "started": NOW.isoformat(),
                "final_status": ""}]
    seams = _seams(kill_file_exists=lambda: True, rows=lambda: running)
    v = lane.evaluate("devin", _cfg(), seams)
    assert not v.allow and "kill file present" in v.reasons
    # the running row is untouched: still live, and evaluate writes nothing
    assert lane._live(running, "devin") == 1


def test_held_row_falls_back_local_after_N():
    cfg = _cfg()                                    # fallback_after_min 30
    assert lane.fallback_due(NOW - timedelta(minutes=31), NOW, cfg) is True
    assert lane.fallback_due(NOW - timedelta(minutes=29), NOW, cfg) is False
    never = _cfg(fallback_after_min=0)
    assert lane.fallback_due(NOW - timedelta(days=7), NOW, never) is False


def test_cloud_does_not_consume_local_slots():
    """A pid-0 cloud record never changes admission._running's count."""
    from directive_queue_mcp import admission
    cloud = {"where": "cloud-devin", "pid": 0, "proc_started": "",
             "final_status": ""}
    local = {"where": "local", "pid": 1234, "proc_started": "",
             "final_status": ""}
    directives = [SimpleNamespace(status="In progress", repo="Repo",
                                  path=Path("A.md")),
                  SimpleNamespace(status="In progress", repo="Repo",
                                  path=Path("B.md"))]
    seams = SimpleNamespace(
        last_runs=lambda: {("repo", "a.md"): local, ("repo", "b.md"): cloud},
        directives=lambda: directives,
        pid_alive=lambda pid, _started: pid > 0)
    assert admission._running(seams) == 1


def test_closed_session_counts_once_and_not_live():
    """runs.jsonl is append-only: a finished session's closing row shares its
    provider_session_id and a final_status - the session closes for _live and
    still counts once for _today."""
    open_row = {"where": "cloud-devin", "provider_session_id": "s1",
                "started": NOW.isoformat(), "final_status": ""}
    closing = {"where": "cloud-devin", "provider_session_id": "s1",
               "started": NOW.isoformat(), "final_status": "finished"}
    other = {"where": "cloud-devin", "provider_session_id": "s2",
             "started": NOW.isoformat(), "final_status": ""}
    rows = [open_row, closing, other]
    assert lane._live(rows, "devin") == 1
    assert lane._today(rows, "devin", NOW) == 2
    # before the closing row the session was live
    assert lane._live([open_row, other], "devin") == 2
    cfg = _cfg(devin=DevinCaps(max_concurrent=1, max_per_day=10,
                             max_quota_pct=60))
    v = lane.evaluate("devin", cfg, _seams(rows=lambda: rows))
    assert "devin live 2/1" not in v.reasons
    assert any("devin live 1/1" in r for r in v.reasons)


def test_open_session_matches_repo_and_file_and_ignores_closed_sessions():
    """The dispatch dedup reads the same append-only session shape lane._live
    does: same provider_session_id, any final_status row closes the session."""
    open_row = {"where": "cloud-devin", "repo": "DemoRepo", "file": "A.md",
                "provider_session_id": "s-open", "final_status": None}
    closing = dict(open_row, provider_session_id="s-closed", final_status="failed")
    closed_open = dict(closing, final_status=None)
    other_file = dict(open_row, file="B.md", provider_session_id="s-other")
    legacy = {"repo": "DemoRepo", "file": "Legacy.md",
              "provider_session_id": "s-legacy", "final_status": None}
    rows = [closed_open, closing, other_file, legacy, open_row]
    found = ledger.open_session(rows, "demorepo", "a.md")
    assert found is open_row
    assert ledger.open_session(rows, "DemoRepo", "B.md") is other_file
    assert ledger.open_session(rows, "DemoRepo", "legacy.md") is legacy
    assert ledger.open_session([closed_open, closing], "DemoRepo", "A.md") is None
    assert ledger.open_session(rows, "DemoRepo", "missing.md") is None


def test_dry_run_allows_with_flag():
    v = lane.evaluate("devin", _cfg(), _seams())    # dry_run True in _cfg
    assert v.allow is True and v.dry_run is True
    assert lane.evaluate("devin", _cfg(dry_run=False),
                       _seams()).dry_run is False


def test_all_reasons_collected():
    cfg = _cfg(devin=DevinCaps(max_concurrent=0, max_per_day=0,
                             max_quota_pct=0))
    seams = _seams(kill_file_exists=lambda: True,
                   devin_reading=lambda: Reading(False, {}, "gone"))
    v = lane.evaluate("devin", cfg, seams)
    assert not v.allow
    for fragment in ("kill file present", "devin max_concurrent is 0",
                     "devin daily cap", "devin meter unreadable",
                     "devin max_quota_pct is 0"):
        assert any(fragment in r for r in v.reasons), fragment


def test_zero_ceilings_hold_even_when_enabled():
    v = lane.evaluate("devin", CloudSettings(enabled=True), _seams())
    assert not v.allow and "devin max_concurrent is 0" in v.reasons
    v = lane.evaluate("claude", CloudSettings(enabled=True), _seams())
    assert not v.allow and "claude max_window_pct is 0" in v.reasons
