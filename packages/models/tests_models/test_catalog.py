"""catalog.parse_models against a checked-in slice of real `devin models list`
output: aliases, Free variants, -fast/-priority suffixes, `new` flags, a
context-less row and lines that must be skipped."""

from pathlib import Path

import pytest

from agentflow_models.catalog import Catalog, parse_models

FIXTURE = Path(__file__).parent / "fixtures" / "models_list.txt"


@pytest.fixture
def catalog() -> Catalog:
    return parse_models(FIXTURE.read_text(encoding="utf-8"))


def test_families(catalog):
    assert [f.id for f in catalog.families] == [
        "claude-opus-5.5", "swe-2", "gpt-6-astra", "adaptive", "fusion",
    ]
    opus = catalog.families[0]
    assert opus.name == "Claude Opus 5.5"
    assert opus.aliases == ("opus",)
    assert catalog.families[1].aliases == ("swe",)
    assert catalog.families[2].aliases == ()


def test_priced_variant(catalog):
    var = catalog.variant("claude-opus-5-5-medium")
    assert var.label == "Claude Opus 5.5 Medium"
    assert var.context_tokens == 1_000_000
    assert var.input_per_mtok == 4.0
    assert var.cached_per_mtok == 0.2
    assert var.output_per_mtok == 20.0
    assert var.free is False
    assert "new" in var.flags


def test_free_variant(catalog):
    for var in catalog.family("swe-2").variants:
        assert var.free is True
        assert var.context_tokens == 262_000
        assert var.input_per_mtok is None


def test_suffix_flags(catalog):
    fast = catalog.variant("claude-opus-5-5-high-fast")
    assert "fast" in fast.flags
    assert fast.output_per_mtok == 40.0
    priority = catalog.variant("gpt-6-astra-medium-priority")
    assert "priority" in priority.flags
    assert priority.input_per_mtok == 20.0


def test_contextless_row(catalog):
    adaptive = catalog.variant("adaptive")
    assert adaptive.context_tokens is None
    assert adaptive.input_per_mtok == 0.5
    assert adaptive.free is False


def test_sidekick_pricing_dropped(catalog):
    fusion = catalog.variant("fusion-claude-fable-5-1-medium-sidekick-gpt-5-6-luna-high")
    assert fusion.input_per_mtok == 10.0
    assert fusion.output_per_mtok == 50.0


def test_junk_lines_skipped(catalog):
    # The three junk lines under Fusion parse as nothing.
    assert len(catalog.family("fusion").variants) == 1


def test_header_and_footer_are_not_families(catalog):
    assert catalog.family("available models") is None
    assert catalog.family("pass a family slug") is None


def test_lookups(catalog):
    assert catalog.family("OPUS").id == "claude-opus-5.5"
    assert catalog.family("swe").id == "swe-2"
    assert catalog.family("nope") is None
    assert catalog.variant("SWE-2-MEDIUM").id == "swe-2-medium"
    assert catalog.variant("nope") is None
    assert len(catalog.variants()) == 10


def test_empty_and_garbage():
    assert parse_models("").families == ()
    assert parse_models("not a listing\njust words\n").families == ()


def test_roundtrip(catalog):
    again = Catalog.from_dict(catalog.to_dict())
    assert again == catalog
