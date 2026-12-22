"""inventory: refresh writes the snapshot through a fake CLI seam; load,
staleness and the list rendering never touch a real process."""

from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from agentflow_models import inventory
from agentflow_models.catalog import parse_models

FIXTURE = (Path(__file__).parent / "fixtures" / "models_list.txt").read_text(
    encoding="utf-8")


def test_refresh_writes_snapshot(tmp_path):
    calls = []

    def fake_run(argv):
        calls.append(argv)
        return FIXTURE

    path, catalog = inventory.refresh(tmp_path / "models", run=fake_run,
                                      now=datetime(2026, 9, 23, 15, 30))
    assert calls == [["devin", "models", "list"]]
    assert path == tmp_path / "models" / "models_catalog.json"
    assert path.exists()
    assert len(catalog.families) == 5
    assert catalog.fetched_at == "2026-09-23T15:30:00"

    loaded = inventory.load_snapshot(tmp_path / "models")
    assert loaded == catalog


def test_refresh_uses_devin_cli_arg(tmp_path):
    calls = []
    inventory.refresh(tmp_path, devin_cli="C:/bin/devin.exe",
                      run=lambda argv: calls.append(argv) or FIXTURE)
    assert calls[0][0] == "C:/bin/devin.exe"


def test_refresh_error_propagates(tmp_path):
    def boom(argv):
        raise inventory.RefreshError("devin not found")

    with pytest.raises(inventory.RefreshError):
        inventory.refresh(tmp_path, run=boom)
    assert not (tmp_path / "models_catalog.json").exists()


def test_load_snapshot_missing_and_malformed(tmp_path):
    assert inventory.load_snapshot(tmp_path) is None
    (tmp_path / "models_catalog.json").write_text("not json", encoding="utf-8")
    assert inventory.load_snapshot(tmp_path) is None


def test_staleness():
    catalog = parse_models(FIXTURE)
    fresh = replace(catalog, fetched_at=datetime.now().astimezone().isoformat())
    assert inventory.stale_warning(fresh) is None

    old = replace(
        catalog,
        fetched_at=(datetime.now().astimezone() - timedelta(days=8)).isoformat())
    warning = inventory.stale_warning(old)
    assert "8 days old" in warning
    assert "refresh" in warning

    unstamped = parse_models(FIXTURE)  # parse alone never sets fetched_at
    assert inventory.stale_warning(unstamped) is not None


def test_render_list():
    catalog = parse_models(FIXTURE)
    text = inventory.render_list(catalog)
    assert "Claude Opus 5.5 (claude-opus-5.5)" in text
    assert "aliases: opus" in text
    assert "swe-2-medium" in text
    assert "free" in text
    assert "5 families, 10 variants" in text
    # An unstamped catalog carries the staleness warning.
    assert text.startswith("warning:")
