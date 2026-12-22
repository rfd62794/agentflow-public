"""Model catalog changes and free-offer notices (deterministic core)."""

from datetime import datetime, timedelta, timezone

import pytest

from agentflow_models import changes, inventory
from agentflow_models.catalog import Catalog, Family, Variant

ENDS = datetime(2026, 12, 4, 18, 0, tzinfo=timezone.utc)
OFFER = changes.Offer("Flash offer", ENDS, ("flash-high", "flash-max"), "https://example.invalid/offer")


def catalog(*variants):
    return Catalog(families=(Family("Fam", "fam", (), variants),))


def free(uid):
    return Variant(uid, uid, free=True)


def paid(uid, price_in=0.5, price_out=2.5):
    return Variant(uid, uid, input_per_mtok=price_in, output_per_mtok=price_out)


def test_diff_reports_cost_changes_first():
    old = catalog(free("swe-a"), paid("swe-b"), paid("gone"), paid("same"))
    new = catalog(paid("swe-a"), paid("swe-b", price_out=5), paid("same"), free("fresh"))

    found = changes.diff(old, new)

    assert [(c.kind, c.model) for c in found] == [
        ("became-paid", "swe-a"), ("repriced", "swe-b"), ("removed", "gone"), ("added", "fresh")]
    assert found[0].detail == "free -> $0.5 input, $2.5 output"


def test_diff_of_equal_catalogs_is_empty():
    same = catalog(free("a"), paid("b"))
    assert changes.diff(same, same) == []


@pytest.mark.parametrize("before_end, state", [
    (timedelta(days=4), None),
    (timedelta(days=3), "ending-soon"),
    (timedelta(minutes=1), "ending-soon"),
    (timedelta(0), "ended-but-listed-free"),
    (timedelta(days=-2), "ended-but-listed-free"),
])
def test_notice_states_around_the_end(before_end, state):
    found = changes.notices(catalog(free("flash-high")), [OFFER], ENDS - before_end)

    assert [n.state for n in found] == ([state] if state else [])


def test_no_notice_once_the_catalog_prices_the_models():
    assert changes.notices(catalog(paid("flash-high")), [OFFER], ENDS + timedelta(days=1)) == []


def test_shipped_offers_load_with_offsets_and_sources():
    offers = changes.load_offers()

    assert offers and all(o.ends_at.tzinfo and o.models and o.source.startswith("https://") for o in offers)


def test_offer_without_an_offset_is_refused(tmp_path):
    bad = tmp_path / "offers.toml"
    bad.write_text('[[offer]]\nname = "x"\nends_at = "2026-12-04T18:00:00"\nmodels = ["a"]\nsource = "s"\n',
                   encoding="utf-8")

    with pytest.raises(ValueError, match="UTC offset"):
        changes.load_offers(bad)


def test_render_counts_what_it_cuts_and_says_when_quiet():
    many = [changes.Change("added", f"m{i}") for i in range(5)] + [changes.Change("became-paid", "x", "free -> $1")]

    text = changes.render(many, [], limit=2)

    assert text.splitlines()[0].startswith("became-paid: x")
    assert text.splitlines()[-1] == "... and 3 more added or removed"
    assert changes.render([], []) == "no model changes and no free offer ending soon"


def test_refresh_keeps_the_previous_snapshot(tmp_path):
    first = "Fam (fam)\n  swe-x    X  [1M context, Free]\n"
    second = "Fam (fam)\n  swe-x    X  [1M context, $1 / 1M Input · $2 / 1M Output]\n"

    inventory.refresh(tmp_path, run=lambda argv: first)
    assert inventory.load_snapshot(tmp_path, inventory.PREVIOUS_NAME) is None
    inventory.refresh(tmp_path, run=lambda argv: second)

    found = changes.diff(inventory.load_snapshot(tmp_path, inventory.PREVIOUS_NAME),
                         inventory.load_snapshot(tmp_path))
    assert [(c.kind, c.model) for c in found] == [("became-paid", "swe-x")]


FREE = "Fam (fam)\n  swe-x    X  [1M context, Free]\n"
PAID = "Fam (fam)\n  swe-x    X  [1M context, $1 / 1M Input \u00b7 $2 / 1M Output]\n"
LATER = datetime(2026, 12, 2, 9, 0)


@pytest.mark.parametrize("listing", ["", "\n", "Error: not logged in. Run `devin auth login`.\n"])
def test_a_listing_with_no_models_is_refused_and_writes_nothing(tmp_path, listing):
    inventory.refresh(tmp_path, run=lambda argv: PAID)
    snapshot = (tmp_path / inventory.SNAPSHOT_NAME).read_bytes()

    for _ in range(2):                                  # a second one must not destroy the copy either
        with pytest.raises(inventory.RefreshError, match="no models"):
            inventory.refresh(tmp_path, run=lambda argv: listing)

    assert (tmp_path / inventory.SNAPSHOT_NAME).read_bytes() == snapshot
    assert not (tmp_path / inventory.PREVIOUS_NAME).exists()


def test_a_first_refresh_with_no_models_writes_no_snapshot(tmp_path):
    with pytest.raises(inventory.RefreshError):
        inventory.refresh(tmp_path / "models", run=lambda argv: "")
    assert not (tmp_path / "models" / inventory.SNAPSHOT_NAME).exists()


def test_an_unchanged_refresh_keeps_the_unread_change(tmp_path):
    inventory.refresh(tmp_path, run=lambda argv: FREE)
    inventory.refresh(tmp_path, run=lambda argv: PAID)
    before = (tmp_path / inventory.PREVIOUS_NAME).read_bytes()

    inventory.refresh(tmp_path, run=lambda argv: PAID, now=LATER.astimezone())

    assert (tmp_path / inventory.PREVIOUS_NAME).read_bytes() == before
    assert inventory.load_snapshot(tmp_path).fetched_at.startswith("2026-12-02")
    found = changes.diff(inventory.load_snapshot(tmp_path, inventory.PREVIOUS_NAME), inventory.load_snapshot(tmp_path))
    assert [(c.kind, c.model) for c in found] == [("became-paid", "swe-x")]


def test_a_different_listing_rotates_the_previous_snapshot(tmp_path):
    inventory.refresh(tmp_path, run=lambda argv: FREE)
    inventory.refresh(tmp_path, run=lambda argv: PAID)
    inventory.refresh(tmp_path, run=lambda argv: PAID + "  swe-y    Y  [1M context, Free]\n")

    previous = inventory.load_snapshot(tmp_path, inventory.PREVIOUS_NAME)
    assert [v.id for v in previous.variants()] == ["swe-x"] and not previous.variants()[0].free


def _offers(tmp_path, body):
    path = tmp_path / "offers.toml"
    path.write_text(body, encoding="utf-8")
    return path


GOOD_ROW = '[[offer]]\nname = "x"\nends_at = "2026-12-04T18:00:00+00:00"\nmodels = ["a"]\nsource = "s"\n'


@pytest.mark.parametrize("body, message", [
    ('[[offers]]\nname = "x"\n', "unknown"),                                   # a typo'd table name
    (GOOD_ROW + 'extra = 1\n', "unknown"),
    ("", "no offers"),                                                           # an empty file
    (GOOD_ROW.replace('["a"]', '"a"'), "models"),                                # a string, not a list
    (GOOD_ROW.replace('["a"]', '[]'), "models"),
    (GOOD_ROW.replace('["a"]', '["a", 3]'), "models"),
    (GOOD_ROW.replace('name = "x"\n', ''), "name"),
    (GOOD_ROW.replace('source = "s"\n', ''), "source"),
])
def test_bad_offer_files_raise(tmp_path, body, message):
    with pytest.raises(ValueError, match=message):
        changes.load_offers(_offers(tmp_path, body))


def test_a_good_offer_file_still_loads(tmp_path):
    assert [o.name for o in changes.load_offers(_offers(tmp_path, GOOD_ROW))] == ["x"]


def test_the_flash_offer_names_the_desktop_models_page():
    flash = next(o for o in changes.load_offers() if "Flash" in o.name)
    assert flash.source.startswith("https://docs.devin.ai/desktop/models")
