"""The tick's offer filter (Strict Pools part 1): queue_maintenance runs the
Approved rows through directive_queue_mcp.repo_guard.offerable before the
dispatch loop, so an Approved row - pooled devin/devin-any or any other
assignee - for a repo this install excludes is never offered. An allowed
repo's row dispatches exactly as before."""

import pytest

from agentflow_loop import tick
from directive_queue_mcp import config as queue_config

from tests_loop.test_tick import NOW, d, fake_deps, settings


@pytest.fixture
def excluded_install(monkeypatch):
    """This install ('t') excludes repo R - the queue-side reader the offer
    filter consults is patched, no live toml is read."""
    monkeypatch.setattr(queue_config, "exclude_repos", lambda env=None: ("R",))
    return "t"


def test_an_excluded_repo_is_never_offered(tmp_path, excluded_install, capsys):
    s, calls = settings(tmp_path), []
    deps = fake_deps([d("R", "A.md", "Approved", assigned="devin"),
                      d("R", "B.md", "Approved", assigned="devin-any"),
                      d("S", "C.md", "Approved", assigned="devin")], calls)
    out = tick.queue_maintenance(s, deps, NOW, 0)
    # The excluded rows never reach redispatch; the allowed row dispatches.
    assert calls == [("redispatch", "S", "C.md")]
    assert out["dispatched"] == ["S/C.md"] and out["errors"] == []
    assert capsys.readouterr().err.count(
        "queue: EXCLUDED offer of R on t by agentflow-tick:") == 2


def test_all_rows_are_offered_when_nothing_is_excluded(tmp_path, monkeypatch):
    monkeypatch.setattr(queue_config, "exclude_repos", lambda env=None: ())
    s, calls = settings(tmp_path), []
    deps = fake_deps([d("R", "A.md", "Approved", assigned="devin-any")], calls)
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert calls == [("redispatch", "R", "A.md")]
    assert out["dispatched"] == ["R/A.md"] and out["errors"] == []


def test_a_malformed_exclusion_offers_nothing(tmp_path, monkeypatch, capsys):
    """Present-but-unreadable fails closed at the offer step too: no row is
    offered, and the log line says why."""
    monkeypatch.setattr(queue_config, "exclude_repos", lambda env=None: None)
    s, calls = settings(tmp_path), []
    deps = fake_deps([d("S", "C.md", "Approved", assigned="devin")], calls)
    out = tick.queue_maintenance(s, deps, NOW, 0)
    assert calls == [] and out["dispatched"] == []
    assert "malformed" in capsys.readouterr().err
