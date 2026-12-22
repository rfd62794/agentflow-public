"""Smart Inventory §3.5: `agentflow free status` shows used/limit per provider
and the per-task-kind breakdown."""

from datetime import datetime, timedelta
from types import SimpleNamespace

from agentflow_free import limits, status, usage


def settings(tmp_path, lane=None):
    return SimpleNamespace(
        free=lane or {"providers": ["openrouter", "groq"],
                      "models": {"openrouter": "or-m", "groq": "gq-m"},
                      "limits": {"openrouter_requests_per_day": 200}},
        secrets_file=None, state_dir=tmp_path)


def test_status_lists_provider_usage_cap_and_kind_rows(tmp_path):
    now = datetime.now().astimezone()
    s = settings(tmp_path)
    for kind, provider in (("summarize", "openrouter"), ("summarize", "openrouter"),
                           ("ask", "groq")):
        usage.record(tmp_path, {"ts": now.isoformat(timespec="seconds"),
                                "provider": provider, "model": "m", "kind": kind,
                                "tokens_in": 5, "tokens_out": 3, "ok": True})
    text = status.text(s, now)
    assert "openrouter" in text and "groq" in text
    assert "200" in text                        # the configured cap shows
    assert "summarize" in text and "ask" in text   # the kind breakdown shows
    assert "2" in text                          # openrouter's used count


def test_status_shows_learned_cap_source_and_exhaustion(tmp_path):
    now = datetime.now().astimezone()
    s = settings(tmp_path, {"providers": ["gemini"],
                            "models": {"gemini": "gemini-2.5-flash"}})
    limits.learn_cap(tmp_path, "gemini", 50, source="429-derived")
    limits.mark_exhausted(tmp_path, "gemini/gemini-2.5-flash",
                          now + timedelta(hours=3), "429 daily")
    text = status.text(s, now)
    assert "gemini" in text and "49" in text    # the learned cap at 99%
    assert "exhausted until" in text


def test_status_without_inventory_or_usage_never_raises(tmp_path):
    text = status.text(settings(tmp_path))
    assert "no inventory yet" in text
    s = settings(tmp_path, {"providers": []})
    assert "no providers configured" in status.text(s)
