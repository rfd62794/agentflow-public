from pathlib import Path

import pytest

from agentflow_board import focus, model


def make(tmp_path: Path) -> model.Board:
    p = tmp_path / "projects.yaml"
    p.write_text("projects:\n  - {name: Alpha, tier: active, path: C:/GitHub/Alpha, repos: [AlphaTools]}\n"
                 "  - {name: Beta, tier: parked, repo: me/Beta}\n", encoding="utf-8")
    return model.Board.load(p)


def test_set_and_clear(tmp_path):
    b = make(tmp_path)
    assert "Alpha" in focus.set_focus(b, "Alpha")
    assert focus.focus_repos(b) == {"Alpha", "AlphaTools"}
    focus.set_focus(b, None)
    assert focus.focus_repos(b) == set()


def test_unknown_project_is_refused(tmp_path):
    with pytest.raises(KeyError):
        focus.set_focus(make(tmp_path), "Nope")


def test_extra_names_union_with_shared_focus(tmp_path):
    b = make(tmp_path)
    focus.set_focus(b, "Alpha")
    assert focus.focus_repos(b, ["Beta"]) == {"Alpha", "AlphaTools", "Beta"}
    assert focus.focus_repos(b, ["Beta", "Nope"]) == {"Alpha", "AlphaTools", "Beta"}


def test_extra_names_work_without_a_shared_focus(tmp_path):
    b = make(tmp_path)
    assert focus.focus_repos(b, ["Beta"]) == {"Beta"}
    assert focus.focus_repos(b, "Beta") == {"Beta"}


def test_order_is_focus_first_stable_and_complete():
    items = [{"repo": "X", "i": 1}, {"repo": "Alpha", "i": 2}, {"repo": "Y", "i": 3}, {"repo": "alphatools", "i": 4}]
    out = focus.order(items, lambda t: t["repo"], {"Alpha", "AlphaTools"})
    assert [t["i"] for t in out] == [2, 4, 1, 3]
    assert focus.order(items, lambda t: t["repo"], set()) == items
