"""free_provider_report: the providers section of `agentflow free outcomes`
(Free_Provider_Routing §4).

Ledgers are written under tmp_path through usage.record - no provider call,
no live state dir, no live agentflow.toml anywhere in this file.
"""

import json
from datetime import datetime
from types import SimpleNamespace

from agentflow_free import outcomes, usage
from agentflow_loop import free_outcomes_report, free_provider_report

NOW = datetime(2026, 10, 4, 12, 0, 0)


def _settings(tmp_path, free=None):
    return SimpleNamespace(state_dir=tmp_path / "state",
                           free=free or {}, workspace=str(tmp_path / "ws"))


def _row(settings, provider, kind, ok=True, tokens_in=10, tokens_out=5,
         at=None):
    usage.record(settings.state_dir,
                 {"ts": (at or NOW).isoformat(timespec="seconds"),
                  "provider": provider, "model": "m", "kind": kind,
                  "tokens_in": tokens_in, "tokens_out": tokens_out,
                  "ok": ok})


def _predict(settings, workload, ident, prediction, at=None):
    path = settings.state_dir / "free" / outcomes.OUTCOMES_FILE
    outcomes.record_prediction(path, workload=workload, id=ident,
                               prediction=prediction, at=at or NOW)


def _ctx():
    return SimpleNamespace(directive=lambda repo, file: None,
                           head_commit=lambda d: None,
                           verify_report=lambda repo, branch, sha: None,
                           death_events=[], unknowns=[],
                           draft_status=lambda sig: None, now=NOW)


def test_provider_counts_in_report(tmp_path):
    """Per provider: today's calls, ok calls, tokens, cap and used fraction,
    plus the per-(provider, kind) split - in the JSON document and the text."""
    free = {"providers": ["openrouter", "gemini", "groq"],
            "limits": {"openrouter_requests_per_day": 1000,
                       "gemini_requests_per_day": 250,
                       "groq_tokens_per_day": 500000}}
    s = _settings(tmp_path, free)
    _row(s, "openrouter", "draft", tokens_in=100, tokens_out=50)
    _row(s, "openrouter", "review", tokens_in=200, tokens_out=20)
    _row(s, "openrouter", "review", ok=False)
    _row(s, "groq", "classify", tokens_in=30, tokens_out=30)
    # a row from yesterday and a credits probe never count
    _row(s, "openrouter", "draft", at=NOW.replace(day=3))
    usage.record_credits(s.state_dir, "vercel", {"balance": "5",
                                                 "total_used": "0"})

    data = free_provider_report.provider_usage(s, now=NOW)
    assert list(data) == ["openrouter", "gemini", "groq"]
    orow = data["openrouter"]
    assert orow["requests"] == 3 and orow["ok"] == 2
    assert orow["tokens_in"] == 310 and orow["tokens_out"] == 75
    assert orow["cap"] == 1000 and orow["cap_source"] == "configured"
    assert orow["used_fraction"] == 3 / 1000
    assert orow["kinds"]["draft"]["requests"] == 1
    assert orow["kinds"]["review"] == {"requests": 2, "ok": 1,
                                      "tokens_in": 210, "tokens_out": 25}
    # gemini configured but quiet today: zero counts, cap still shown
    assert data["gemini"]["requests"] == 0 and data["gemini"]["cap"] == 250
    # groq's cap is in tokens, so its used fraction is token-based
    grow = data["groq"]
    assert grow["used"] == 60 and grow["cap"] == 500000
    assert grow["used_fraction"] == 60 / 500000

    # the text section: header, one row per provider, per-kind lines under
    lines = free_provider_report.text_lines(s, now=NOW)
    assert lines[1] == "providers:"
    orow_line = next(l for l in lines if l.startswith("openrouter"))
    assert orow_line.split()[1:5] == ["3", "2", "385", "1000"]
    assert any(l.strip().startswith("review") and "2" in l.split()
               for l in lines)
    gline = next(l for l in lines if l.startswith("groq"))
    assert gline.split()[4] == "500000"


def test_provider_section_reaches_the_outcomes_report(tmp_path, capsys):
    """`agentflow free outcomes` carries the provider counts: the text ends
    with the section and summary_json carries the same data under
    "providers"."""
    free = {"providers": ["openrouter"],
            "limits": {"openrouter_requests_per_day": 100}}
    s = _settings(tmp_path, free)
    _row(s, "openrouter", "draft", tokens_in=10, tokens_out=5)
    _predict(s, "review-triage", "review-triage:R/F.md:a", "PASS")
    text = free_outcomes_report.text(s, now=NOW, ctx=_ctx())
    assert "providers:" in text
    assert "openrouter" in text
    doc = free_outcomes_report.summary_json(s, now=NOW, ctx=_ctx())
    assert doc["providers"]["openrouter"]["requests"] == 1
    assert doc["providers"]["openrouter"]["kinds"]["draft"]["ok"] == 1


def test_measured_precision_surfaces_per_provider_kind(tmp_path):
    """Free_Routing_Quality_Learning: the same per-(provider, kind)
    precision routing.order's quality rule reads shows in provider_usage's
    "quality" map and on the per-kind text lines."""
    free = {"providers": ["openrouter", "gemini"],
            "limits": {"openrouter_requests_per_day": 100}}
    s = _settings(tmp_path, free)
    _row(s, "openrouter", "review")
    _row(s, "gemini", "review")
    path = s.state_dir / "free" / outcomes.OUTCOMES_FILE
    outcomes.record_prediction(path, workload="w", id="a", prediction="p",
                               provider="openrouter", model="m", at=NOW)
    outcomes.record_outcome(path, workload="w", id="a", outcome="correct",
                            at=NOW)
    outcomes.record_prediction(path, workload="w", id="b", prediction="p",
                               provider="gemini", model="m", at=NOW)
    outcomes.record_outcome(path, workload="w", id="b", outcome="wrong",
                            at=NOW)

    data = free_provider_report.provider_usage(s, now=NOW)
    assert data["openrouter"]["quality"]["review"] == \
        {"samples": 1, "precision": 1.0}
    assert data["gemini"]["quality"]["review"] == \
        {"samples": 1, "precision": 0.0}
    doc = free_outcomes_report.summary_json(s, now=NOW, ctx=_ctx())
    assert doc["providers"]["gemini"]["quality"]["review"]["samples"] == 1
    lines = free_provider_report.text_lines(s, now=NOW)
    assert any("prec 1.00 (n=1)" in l for l in lines)
    assert any("prec 0.00 (n=1)" in l for l in lines)


def test_no_providers_and_no_rows_is_silent(tmp_path):
    """An unconfigured lane with an empty ledger adds nothing to the text."""
    s = _settings(tmp_path)
    assert free_provider_report.provider_usage(s, now=NOW) == {}
    assert free_provider_report.text_lines(s, now=NOW) == []
    # and --json still serializes (json does the work in report_main)
    doc = free_outcomes_report.summary_json(s, now=NOW, ctx=_ctx())
    assert doc["providers"] == {}
    json.dumps(doc, default=str)
