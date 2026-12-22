"""Trigger TTL for the waits (Inbox_Trigger_TTL_Directive, 2026-11-10).

`inbox.pending` stays the pulse consumer's unfiltered view; the wait probes
(`wait --until-change` and plain `wait`) use `inbox.fresh_pending`, which
drops triggers older than TRIGGER_TTL_S and collapses same-key repeats to
the newest. Stale files are never touched - tmp_path inboxes only.
"""

import os
import time
from datetime import datetime
from types import SimpleNamespace

from agentflow_loop import inbox, waiting
from agentflow_loop.cli_commands import wait as wait_cmd

STALE_S = inbox.TRIGGER_TTL_S + 3600


def _trigger(folder, key, when, age_s=0.0):
    """A real written trigger whose mtime is `age_s` seconds in the past."""
    path = inbox.write(inbox.new_trigger("review", when, key, True), folder)
    if age_s:
        old = time.time() - age_s
        os.utime(path, (old, old))
    return path


class Clock:
    """A monotonic clock `sleep` advances - a wait costs no real time."""

    def __init__(self):
        self.t = 0.0

    def monotonic(self):
        return self.t

    def sleep(self, s):
        self.t += s


def _settings(tmp_path):
    return SimpleNamespace(state_dir=tmp_path / "state", inbox=tmp_path / "inbox")


def _wait_seams(st, clock):
    """default_seams with its real wired `pending` probe; the other probes
    quieted so the test touches no network, git or real files."""
    sm = waiting.default_seams(st)
    sm.mail_newest = lambda since: None
    sm.remote_main = lambda: None
    sm.runs = lambda: {}
    sm.queue_stamp = lambda: ""
    sm.clock = clock.monotonic
    sm.sleep = clock.sleep
    return sm


# --- fresh_pending ---------------------------------------------------------


def test_a_trigger_written_now_is_pending(tmp_path):
    p = _trigger(tmp_path / "inbox", "review:R/f.md@abc",
                 datetime(2026, 11, 10, 12, 0))
    assert inbox.fresh_pending(tmp_path / "inbox") == [p]


def test_a_trigger_older_than_the_ttl_is_not_pending_for_the_waits(tmp_path):
    p = _trigger(tmp_path / "inbox", "review:R/f.md@abc",
                 datetime(2026, 11, 8, 12, 0), age_s=STALE_S)
    assert inbox.fresh_pending(tmp_path / "inbox") == []
    assert inbox.pending(tmp_path / "inbox") == [p]      # unfiltered view unchanged


def test_same_key_repeats_collapse_to_the_newest(tmp_path):
    folder = tmp_path / "inbox"
    old = _trigger(folder, "review:R/f.md@abc", datetime(2026, 11, 10, 9, 0),
                   age_s=3600)
    new = _trigger(folder, "review:R/f.md@abc", datetime(2026, 11, 10, 10, 0))
    other = _trigger(folder, "review:R/g.md@def", datetime(2026, 11, 10, 11, 0))
    assert inbox.fresh_pending(folder) == [new, other]
    assert inbox.pending(folder) == [old, new, other]    # repeats stay on disk


def test_an_empty_or_missing_inbox_is_quiet(tmp_path):
    (tmp_path / "inbox").mkdir()
    assert inbox.fresh_pending(tmp_path / "inbox") == []
    assert inbox.fresh_pending(tmp_path / "nope") == []


# --- wait --until-change ----------------------------------------------------


def test_an_all_stale_inbox_is_quiet_for_until_change(tmp_path):
    st = _settings(tmp_path)
    _trigger(st.inbox, "review:R/f.md@abc", datetime(2026, 11, 8, 12, 0),
             age_s=STALE_S)
    clock = Clock()
    assert waiting.until_change(st, 20, _wait_seams(st, clock)) is None
    assert clock.t == 20.0


def test_a_fresh_trigger_still_wakes_until_change(tmp_path):
    st = _settings(tmp_path)
    p = _trigger(st.inbox, "review:R/f.md@abc", datetime(2026, 11, 10, 12, 0))
    assert waiting.until_change(st, 20, _wait_seams(st, Clock())) == \
        ("trigger", str(p))


# --- plain wait -------------------------------------------------------------


def _patch_wait_clock(monkeypatch, st, clock):
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    monkeypatch.setattr(time, "sleep", clock.sleep)
    monkeypatch.setattr(wait_cmd, "load_settings", lambda: st)


def test_plain_wait_ignores_a_stale_trigger(tmp_path, monkeypatch, capsys):
    st = _settings(tmp_path)
    _trigger(st.inbox, "review:R/f.md@abc", datetime(2026, 11, 8, 12, 0),
             age_s=STALE_S)
    _patch_wait_clock(monkeypatch, st, Clock())
    assert wait_cmd.dispatch(SimpleNamespace(until_change=False, seconds=10)) == 1
    assert capsys.readouterr().out == ""


def test_plain_wait_still_wakes_on_a_fresh_trigger(tmp_path, monkeypatch, capsys):
    st = _settings(tmp_path)
    p = _trigger(st.inbox, "review:R/f.md@abc", datetime(2026, 11, 10, 12, 0))
    _patch_wait_clock(monkeypatch, st, Clock())
    assert wait_cmd.dispatch(SimpleNamespace(until_change=False, seconds=10)) == 0
    assert capsys.readouterr().out.strip() == str(p)
