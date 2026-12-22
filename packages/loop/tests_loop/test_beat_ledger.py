"""Deterministic_Overseer_P0_Measure: the overseer beat ledger. Phase 0 only
measures - the tests pin that appending is fail-soft and the hooks can never
change a verb's output or exit code.
"""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

from agentflow_loop import beat_ledger, beat_ledger_summary

_NOW = datetime(2026, 5, 15, 12, 0, 0).astimezone()


def _s(tmp_path):
    """The settings shape _shared.load_settings' export seam touches."""
    return SimpleNamespace(state_dir=tmp_path, workspace=tmp_path,
                           source=tmp_path / "agentflow.toml",
                           dispatch_logs=tmp_path / "logs")


def _recs(tmp_path):
    return beat_ledger_summary.read(tmp_path)


def _write(tmp_path, ts, kind, **kw):
    rec = {"ts": ts.isoformat(), "kind": kind, "source": "beat",
           "model_turn": False, "tokens": None, "trigger": None, "action": ""}
    rec.update(kw)
    with (tmp_path / "beat-ledger.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")


def test_record_appends_and_never_raises(tmp_path):
    beat_ledger.record(tmp_path, "action", source="beat", model_turn=False,
                       trigger="dead_run", action="reaped 2", now=_NOW)
    beat_ledger.record(tmp_path, "wut", source="beat", model_turn=False,
                       now=_NOW)
    recs = _recs(tmp_path)
    assert [r["kind"] for r in recs] == ["action", "other"]
    assert set(recs[0]) == {"v", "ts", "kind", "source", "model_turn", "tokens",
                            "trigger", "action"}
    assert (recs[0]["source"], recs[0]["model_turn"], recs[0]["trigger"],
            recs[0]["action"]) == ("beat", False, "dead_run", "reaped 2")
    # an unusable state_dir raises nothing and blocks nothing
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    beat_ledger.record(blocker, "action", source="beat", model_turn=False,
                       now=_NOW)


def test_tokens_from_sidecar_else_null(tmp_path):
    (tmp_path / "context-latest.json").write_text(json.dumps(
        {"sess": {"context": 555, "model": "m", "ts": 0}}))
    beat_ledger.record(tmp_path, "other", source="beat", model_turn=True,
                       now=_NOW)
    assert _recs(tmp_path)[-1]["tokens"] == 555
    (tmp_path / "context-latest.json").write_text("{corrupt")
    beat_ledger.record(tmp_path, "other", source="beat", model_turn=True,
                       now=_NOW)
    assert _recs(tmp_path)[-1]["tokens"] is None
    beat_ledger.record(tmp_path, "other", source="beat", model_turn=True,
                       tokens=42, now=_NOW)             # an explicit win
    assert _recs(tmp_path)[-1]["tokens"] == 42


def test_action_is_clipped_and_scrubbed(tmp_path):
    token = "sk-ant-" + "x" * 40
    beat_ledger.record(tmp_path, "other", source="beat", model_turn=False,
                       action="read mail " + token + " then " + "y" * 200,
                       now=_NOW)
    action = _recs(tmp_path)[-1]["action"]
    assert len(action) <= 160
    assert token not in action and "y" * 200 not in action


def test_retention_rotates_once_a_day(tmp_path):
    old, recent = _NOW - timedelta(days=40), _NOW - timedelta(days=1)
    _write(tmp_path, old, "other")
    _write(tmp_path, recent, "mail")
    with (tmp_path / "beat-ledger.jsonl").open("a") as fh:
        fh.write("{corrupt\n")
    beat_ledger.record(tmp_path, "action", source="beat", model_turn=False,
                       now=_NOW)
    assert [r["kind"] for r in _recs(tmp_path)] == ["mail", "action"]
    # same-day rotation does not re-run: a stale line appended now survives
    _write(tmp_path, old, "other")
    beat_ledger.record(tmp_path, "other", source="beat", model_turn=False,
                       now=_NOW + timedelta(hours=1))
    kinds = [r["kind"] for r in _recs(tmp_path)]
    assert kinds == ["mail", "action", "other", "other"]


def test_disabled_writes_nothing(tmp_path):
    beat_ledger.record(tmp_path, "action", source="beat", model_turn=False,
                       cfg={"enabled": False}, now=_NOW)
    assert not (tmp_path / "beat-ledger.jsonl").exists()


def test_summarize_metrics_and_window(tmp_path):
    def r(kind, model=False, tokens=None, trigger=None, days_ago=0):
        return {"ts": (_NOW - timedelta(days=days_ago)).isoformat(),
                "kind": kind, "source": "beat", "model_turn": model,
                "tokens": tokens, "trigger": trigger, "action": ""}

    recs = [r("digest-empty"),
            r("action", model=True, tokens=100, trigger="dead_run"),
            r("action", model=True, tokens=200, trigger="dead_run"),
            r("mail", model=True, trigger="new_mail"),
            r("digest-empty", days_ago=40)]
    s = beat_ledger_summary.summarize(recs, days=7, now=_NOW)
    assert (s["beats"], s["empty"], s["empty_ratio"]) == (4, 1, 0.25)
    assert s["model_turns"] == 3 and s["avg_tokens_per_turn"] == 150
    assert s["top_triggers"][0] == ("dead_run", 2)
    assert s["by_kind"] == {"digest-empty": 1, "action": 2, "mail": 1}
    no_tok = beat_ledger_summary.summarize([r("mail", model=True)],
                                           days=7, now=_NOW)
    assert no_tok["avg_tokens_per_turn"] is None


def test_cli_summary_output(tmp_path, monkeypatch, capsys):
    from agentflow_loop import cli, config
    monkeypatch.setattr(config, "load", lambda: _s(tmp_path))
    assert cli.main(["beat-ledger", "summary"]) == 0
    assert "no records yet" in capsys.readouterr().out
    beat_ledger.record(tmp_path, "action", source="beat", model_turn=True,
                       trigger="dead_run", tokens=100)   # real now: in-window
    assert cli.main(["beat-ledger", "summary", "--days", "7"]) == 0
    out = capsys.readouterr().out
    assert "beats 1" in out and "model turns 1" in out and "dead_run" in out
    assert cli.main(["beat-ledger", "summary", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["beats"] == 1 and data["avg_tokens_per_turn"] == 100


def test_cli_record_unknown_kind_is_other(tmp_path, monkeypatch):
    from agentflow_loop import cli, config
    monkeypatch.setattr(config, "load", lambda: _s(tmp_path))
    assert cli.main(["beat-ledger", "record", "--kind", "nonsense",
                     "--source", "overseer", "--model-turn",
                     "--trigger", "new_mail", "--action", "read 3 msgs"]) == 0
    [r] = _recs(tmp_path)
    assert r["kind"] == "other" and r["source"] == "overseer"
    assert r["model_turn"] is True and r["trigger"] == "new_mail"


def test_beat_hook_records_without_changing_output(tmp_path, monkeypatch, capsys):
    from agentflow_loop import beat, cli, config
    st_ = _s(tmp_path)
    monkeypatch.setattr(config, "load", lambda: st_)
    monkeypatch.setattr(beat, "beat", lambda s: {
        "flow": {"watch": {"dead": []}}, "needs_judgment": [],
        "actions_taken": []})
    assert cli.main(["beat"]) == 0
    assert "needs_judgment: 0 actions_taken: 0" in capsys.readouterr().out
    r = _recs(tmp_path)[-1]
    assert (r["kind"], r["source"], r["trigger"], r["model_turn"]) == \
        ("digest-empty", "beat", "timer", False)
    monkeypatch.setattr(beat, "beat", lambda s: {
        "flow": {}, "needs_judgment": [
            beat.Judgment("review_failed", "R/X.md", "red")],
        "actions_taken": [{"action": "reap", "ref": "devin-9",
                           "outcome": "ok"}]})
    assert cli.main(["beat"]) == 0
    out = capsys.readouterr().out
    assert "needs_judgment: 1 actions_taken: 1" in out  # the old shape, intact
    r = _recs(tmp_path)[-1]
    assert r["kind"] == "action" and r["trigger"] == "review_failed"
    assert r["action"] == "1 actions, 1 judgments"


def test_record_with_cadence(tmp_path):
    """Adaptive_Overseer_Beat_Cadence: `beat-next` rides the same ledger line
    via the optional `cadence` object - whitelisted keys only, absent by
    default so old readers see the old shape."""
    beat_ledger.record(tmp_path, "other", source="overseer", model_turn=False,
                       trigger="beat-next",
                       cadence={"streak": 3, "wait_min": 8.0, "digest_s": 240,
                                "reported": True, "extra": "dropped"},
                       now=_NOW)
    rec = _recs(tmp_path)[-1]
    assert rec["cadence"] == {"streak": 3, "wait_min": 8.0, "digest_s": 240,
                              "reported": True}
    beat_ledger.record(tmp_path, "other", source="overseer", model_turn=False,
                       now=_NOW)
    assert "cadence" not in _recs(tmp_path)[-1]
    beat_ledger.record(tmp_path, "other", source="overseer", model_turn=False,
                       cadence="not-a-dict", now=_NOW)
    assert "cadence" not in _recs(tmp_path)[-1]


def test_news_hook_fail_soft(tmp_path, monkeypatch, capsys):
    import io
    import sys
    from agentflow_loop import config, news
    from agentflow_loop.cli_commands import news as news_cmd
    monkeypatch.setattr(config, "load", lambda: _s(tmp_path))
    monkeypatch.setattr(news, "fetch_if_stale", lambda *a, **k: None)
    monkeypatch.setattr(news, "for_session", lambda *a, **k: ["Peer main moved"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(
        {"session_id": "s1", "cwd": str(tmp_path)})))
    assert news_cmd._news(True) == 0
    assert "Peer main moved" in capsys.readouterr().out
    r = _recs(tmp_path)[-1]
    assert (r["kind"], r["source"]) == ("other", "news-hook")

    def boom(*a, **k):
        raise RuntimeError("ledger disk full")
    monkeypatch.setattr(beat_ledger, "record", boom)
    assert news_cmd._news(True) == 0                     # still exits 0
    assert "Peer main moved" in capsys.readouterr().out  # output unchanged
