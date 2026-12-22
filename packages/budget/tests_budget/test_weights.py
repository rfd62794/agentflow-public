import pytest

from agentflow_budget import weights


def test_family_mapping():
    assert weights.family("claude-opus-5") == "opus"
    assert weights.family("claude-haiku-4-5-20251001") == "haiku"
    assert weights.family("claude-sonnet-4-5") == "sonnet"
    assert weights.family("fable-3") == "fable"


def test_family_unknown_defaults_sonnet():
    assert weights.family("gpt-5") == "sonnet"
    assert weights.family("") == "sonnet"


def test_units_real_usage_line():
    # the real line from the directive: claude-opus-5
    usage = {
        "input_tokens": 2,
        "cache_creation_input_tokens": 31205,
        "cache_read_input_tokens": 29951,
        "output_tokens": 339,
    }
    base = (2 + 31205) * 1.0 + 29951 * 0.1 + 339 * 5.0
    assert weights.units(usage, "claude-opus-5") == pytest.approx(base * 5.0)


def test_units_sonnet_is_unweighted():
    usage = {"input_tokens": 100, "output_tokens": 10}
    assert weights.units(usage, "claude-sonnet-4") == pytest.approx(100.0 + 50.0)


def test_units_missing_keys_count_zero():
    assert weights.units({}, "claude-opus-5") == 0.0


def test_units_custom_weights():
    usage = {"output_tokens": 10}
    assert weights.units(usage, "claude-haiku-4", {"haiku": 2.0}) == pytest.approx(100.0)
