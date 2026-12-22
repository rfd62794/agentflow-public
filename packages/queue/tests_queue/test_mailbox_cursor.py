"""The cursor file's safety net (Mailbox_History_And_Backlog): atomic writes that
leave the old value intact when a replace is interrupted, the .bak recovery of a
missing or corrupt main file, the fresh-vs-corrupt distinction the first-read
guard reads, and adopt_cursor's never-backwards fold."""

import json
import os

import pytest

from directive_queue_mcp import mailbox_client as mc          # the re-exports
from directive_queue_mcp import mailbox_cursor as mcur

MID = "01MID00000000000000000MID-x"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    return tmp_path


def test_write_cursor_is_atomic_and_keeps_the_previous_value(home, tmp_path,
                                                             monkeypatch):
    path = tmp_path / "mailbox-x.cursor"
    mc.write_cursor(path, (5, MID))
    assert json.loads(path.read_text()) == {"seq": 5, "key": MID}
    mc.write_cursor(path, (9, "01MID00000000000000000MIE-x"))
    # the previous value moved to .bak before the replace
    assert json.loads((tmp_path / "mailbox-x.cursor.bak").read_text())["seq"] == 5

    def interrupted(*_a):
        raise OSError("interrupted")

    monkeypatch.setattr(os, "replace", interrupted)
    with pytest.raises(OSError):
        mc.write_cursor(path, (12, "01MID00000000000000000MIF-x"))
    # the failed replace never touched the file - and the backup now mirrors it
    assert json.loads(path.read_text())["seq"] == 9
    assert json.loads((tmp_path / "mailbox-x.cursor.bak").read_text())["seq"] == 9
    assert not list(tmp_path.glob("*.tmp"))                  # the temp file is gone


def test_a_corrupt_cursor_recovers_through_the_backup(home, tmp_path):
    path = tmp_path / "mailbox-x.cursor"
    (tmp_path / "mailbox-x.cursor.bak").write_text(
        json.dumps({"seq": 7, "key": MID}), encoding="utf-8")
    path.write_text('{"seq": 7, "key": "01MID', encoding="utf-8")   # a torn write
    pair, state = mcur.cursor_state(path)
    assert pair == (7, MID) and state == "bak"
    assert mc.read_cursor(path) == pair                      # the re-export reads it too


def test_a_missing_cursor_recovers_through_the_backup(home, tmp_path):
    path = tmp_path / "mailbox-x.cursor"
    (tmp_path / "mailbox-x.cursor.bak").write_text(
        json.dumps({"seq": 3, "key": MID}), encoding="utf-8")
    assert mcur.cursor_state(path) == ((3, MID), "bak")


def test_only_both_files_missing_reports_fresh_and_a_corrupt_pair_reports_corrupt(
        home, tmp_path):
    missing = tmp_path / "mailbox-x.cursor"
    assert mcur.cursor_state(missing) == ((0, ""), "fresh")
    missing.write_text("not a cursor at all", encoding="utf-8")
    assert mcur.cursor_state(missing) == ((0, ""), "corrupt")
    # a parseable legacy integer file is not corrupt - it is a seq floor
    missing.write_text("41", encoding="utf-8")
    assert mcur.cursor_state(missing) == ((41, ""), "file")


def test_adopt_cursor_takes_the_furthest_point_and_never_lowers(home):
    high = "01ZZZZ0000000000000000ZZ-x"
    low = "01AAAA0000000000000000AA-x"
    mcur.write_cursor(mcur.cursor_path("from"), (9, high))
    mcur.write_cursor(mcur.cursor_path("to"), (3, low))
    assert mcur.adopt_cursor("from", "to") == (9, high)
    assert mcur.read_cursor(mcur.cursor_path("to")) == (9, high)
    # and a lower donor cannot drag a cursor back
    assert mcur.adopt_cursor("to", "from") == (9, high)
    assert mcur.read_cursor(mcur.cursor_path("from")) == (9, high)


def test_the_reexports_keep_mailbox_clients_callers_working(home):
    assert mc.cursor_pair('{"seq": 4, "key": "k"}') == (4, "k")
    assert mc.cursor_pair("12") == (12, "")
    assert mc.cursor_pair(MID) == (0, MID)
    mc.save_cursor("x", (2, MID))
    assert mc.load_cursor("x") == (2, MID)
