"""focus_state.py: the hard/hyper level record - read-time expiry, the off/soft
derivation from Board.focus, and the copy a collective status document publishes
(hyper-focus spec §1, §2.1). Mirrors test_power.py's own shape."""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from agentflow_loop import focus_state

NOW = datetime(2026, 9, 26, 14, 30).astimezone()   # aware, matching the real callers

PROJECTS = ("projects:\n"
            "  - {name: Alpha, tier: active, path: C:/GitHub/Alpha, repos: [AlphaTools]}\n"
            "  - {name: Beta, tier: parked, repo: me/Beta}\n")


def s(tmp_path, focus=None, **kw):
    """Settings with a real projects.yaml; `focus` names the board's focused project."""
    board = tmp_path / "projects.yaml"
    board.write_text((f"focus: {focus}\n" if focus else "") + PROJECTS, encoding="utf-8")
    return SimpleNamespace(state_dir=tmp_path, board_file=board, **kw)


def test_no_board_and_no_state_file_is_off(tmp_path):
    st = SimpleNamespace(state_dir=tmp_path)          # no board_file at all
    assert focus_state.current(st, NOW) == "off"
    assert focus_state.published(st, NOW) is None


def test_off_when_unfocused_regardless_of_a_stored_level(tmp_path):
    st = s(tmp_path)                                   # board with no focus line
    focus_state.set_level(st, "hyper", set_by="test", now=NOW)
    assert focus_state.current(st, NOW) == "off"      # a level with no focus is nothing


def test_soft_when_focused_with_no_level_record(tmp_path):
    assert focus_state.current(s(tmp_path, focus="Alpha"), NOW) == "soft"


def test_the_level_read_write_cycle(tmp_path):
    st = s(tmp_path, focus="Alpha")
    rec = focus_state.set_level(st, "hard", for_=timedelta(minutes=90),
                              set_by="robert-via-cli", now=NOW)
    data = json.loads((tmp_path / "focus.json").read_text(encoding="utf-8"))
    assert data == rec
    assert data["level"] == "hard" and data["set_by"] == "robert-via-cli"
    until = datetime.fromisoformat(data["until"]) - datetime.fromisoformat(data["since"])
    assert until == timedelta(minutes=90)


def test_an_expired_until_is_soft_again(tmp_path):
    st = s(tmp_path, focus="Alpha")
    focus_state.set_level(st, "hyper", for_=timedelta(minutes=30), set_by="t", now=NOW)
    assert focus_state.current(st, NOW + timedelta(minutes=29)) == "hyper"
    assert focus_state.current(st, NOW + timedelta(minutes=31)) == "soft"


def test_a_level_without_for_never_expires(tmp_path):
    st = s(tmp_path, focus="Alpha")
    focus_state.set_level(st, "hard", now=NOW)
    assert "until" not in json.loads((tmp_path / "focus.json").read_text(encoding="utf-8"))
    assert focus_state.current(st, NOW + timedelta(days=30)) == "hard"


def test_an_unreadable_or_unknown_level_file_is_soft(tmp_path):
    st = s(tmp_path, focus="Alpha")
    (tmp_path / "focus.json").write_text("not json {", encoding="utf-8")
    assert focus_state.current(st, NOW) == "soft"
    (tmp_path / "focus.json").write_text('{"level": "laser"}', encoding="utf-8")
    assert focus_state.current(st, NOW) == "soft"     # an unknown level is no record


def test_an_unknown_level_is_refused(tmp_path):
    with pytest.raises(ValueError):
        focus_state.set_level(s(tmp_path, focus="Alpha"), "laser", now=NOW)
    assert not (tmp_path / "focus.json").exists()


def test_drop_to_soft_removes_the_record_and_reports_it(tmp_path):
    st = s(tmp_path, focus="Alpha")
    focus_state.set_level(st, "hard", set_by="cli", now=NOW)
    dropped = focus_state.drop_to_soft(st, NOW)
    assert dropped["level"] == "hard"
    assert not (tmp_path / "focus.json").exists()
    assert focus_state.current(st, NOW) == "soft"      # still focused, ordering-only
    assert focus_state.drop_to_soft(st, NOW) is None   # nothing to drop twice


def test_published_carries_project_level_until_and_set_by(tmp_path):
    st = s(tmp_path, focus="Alpha")
    assert focus_state.published(st, NOW) == \
        {"project": "Alpha", "level": "soft", "until": None, "set_by": None}
    focus_state.set_level(st, "hyper", for_=timedelta(hours=8), set_by="cli", now=NOW)
    assert focus_state.published(st, NOW) == \
        {"project": "Alpha", "level": "hyper",
         "until": (NOW + timedelta(hours=8)).isoformat(), "set_by": "cli"}
    st = s(tmp_path, focus=None)                        # unfocused: nothing to adopt
    assert focus_state.published(st, NOW) is None
