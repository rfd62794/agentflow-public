"""judge_model: --judge-model parsing (first-colon split keeps ':free'),
lane pinning without mutation, and the served-model guard that turns a
silent substitution into an error row."""

import pytest

from agentflow_loop import eval_judge as ej
from agentflow_loop import judge_model as jm


def test_parse_keeps_a_slug_own_colons():
    assert jm.parse("openrouter:nvidia/nemotron-3-ultra-550b-a55b:free") == (
        "openrouter", "nvidia/nemotron-3-ultra-550b-a55b:free")
    assert jm.parse("groq:openai/gpt-oss-120b") == ("groq", "openai/gpt-oss-120b")


def test_parse_none_and_empty_mean_unpinned():
    assert jm.parse(None) is None and jm.parse("") is None


def test_parse_rejects_an_unknown_provider_with_the_valid_names():
    with pytest.raises(ValueError) as err:
        jm.parse("anthropic:claude-x")
    for name in ("openrouter", "gemini", "groq", "vercel"):
        assert name in str(err.value)


def test_pin_lane_copies_and_pins_without_mutating():
    lane = {"providers": ["gemini", "openrouter"],
            "models": {"gemini": "gemini-x", "openrouter": "old-slug"},
            "other": 1}
    pinned = jm.pin_lane(lane, ("openrouter", "slug-y"))
    assert pinned["providers"] == ["openrouter"]
    assert pinned["models"]["openrouter"] == "slug-y"
    assert pinned["models"]["gemini"] == "gemini-x" and pinned["other"] == 1
    assert lane["providers"] == ["gemini", "openrouter"]
    assert lane["models"]["openrouter"] == "old-slug"   # input untouched


def test_pin_lane_accepts_the_raw_spec_string():
    pinned = jm.pin_lane({}, "groq:slug-z")
    assert pinned == {"providers": ["groq"],
                      "models": {"groq": "slug-z"}}


def test_guard_scores_a_served_other_model_as_error():
    pinned = ("openrouter", "slug-y")
    ask_other = lambda p: (True, "VERDICT: accept\nSCOPE: kept\nEVIDENCE: x",
                           {"model": "slug-z"})
    out = ej.judge_one(jm.guard(ask_other, pinned[1]), "p")
    assert out["verdict"] == "error"
    assert "pinned model slug-y not served; got slug-z" in out["evidence"]


def test_guard_passes_the_pinned_model_through():
    ask = lambda p: (True, "VERDICT: accept\nSCOPE: kept\nEVIDENCE: x",
                     {"model": "slug-y"})
    out = ej.judge_one(jm.guard(ask, "slug-y"), "p")
    assert out["verdict"] == "accept" and out["model"] == "slug-y"
