"""`agentflow models changes`: its exit codes - 0 all clear, 2 no snapshot, 10 act or look."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agentflow_loop import models
from agentflow_models import changes, inventory

FREE = "Fam (fam)\n  swe-x    X  [1M context, Free]\n"
PAID = "Fam (fam)\n  swe-x    X  [1M context, $1 / 1M Input \u00b7 $2 / 1M Output]\n"
ELSE = "Fam (fam)\n  swe-y    Y  [1M context, Free]\n"


@pytest.fixture(autouse=True)
def _no_shipped_offers(monkeypatch):
    """The shipped offers end on real dates; these tests are about the command."""
    far = datetime.now(timezone.utc) + timedelta(days=90)
    monkeypatch.setattr(changes, "load_offers", lambda *a, **k: [changes.Offer("o", far, ("none",), "https://x")])


def _settings(tmp_path):
    return SimpleNamespace(state_dir=tmp_path, devin_cli="devin")


def _refresh(tmp_path, text, now=None):
    inventory.refresh(tmp_path / "models", run=lambda argv: text, now=now)


def _run(tmp_path):
    return models.main(_settings(tmp_path), SimpleNamespace(models_cmd="changes"))


def test_exit_2_without_a_snapshot(tmp_path, capsys):
    assert _run(tmp_path) == 2
    assert "no snapshot" in capsys.readouterr().err


def test_exit_0_when_nothing_changed_and_nothing_is_wrong(tmp_path, capsys):
    _refresh(tmp_path, FREE)
    assert _run(tmp_path) == 0
    assert "warning" not in capsys.readouterr().out


def test_exit_10_when_a_model_became_paid(tmp_path, capsys):
    _refresh(tmp_path, FREE)
    _refresh(tmp_path, PAID)
    assert _run(tmp_path) == 10
    assert "became-paid: swe-x" in capsys.readouterr().out


def test_exit_10_when_the_snapshot_is_stale(tmp_path, capsys):
    _refresh(tmp_path, FREE, now=datetime.now().astimezone() - timedelta(days=30))
    assert _run(tmp_path) == 10
    assert "warning: snapshot is 30 days old" in capsys.readouterr().out


def test_exit_10_when_the_previous_snapshot_is_unreadable(tmp_path, capsys):
    _refresh(tmp_path, FREE)
    _refresh(tmp_path, ELSE)
    (tmp_path / "models" / inventory.PREVIOUS_NAME).write_text("{trunc", encoding="utf-8")
    assert _run(tmp_path) == 10
    assert "previous snapshot" in capsys.readouterr().out


def test_exit_10_when_the_offers_file_is_bad(tmp_path, capsys, monkeypatch):
    _refresh(tmp_path, FREE)

    def bad(*a, **k):
        raise ValueError("free offers: unknown top-level key 'offers'")

    monkeypatch.setattr(changes, "load_offers", bad)
    assert _run(tmp_path) == 10
    assert "free offers" in capsys.readouterr().out
