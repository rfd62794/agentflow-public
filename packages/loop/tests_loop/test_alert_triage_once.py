"""alert_triage_once: the `unknown - no runbook` note goes to an alert's Slack
thread once per episode, not on every cooldown re-triage. The marker lives in
the triage state file, so it holds across passes and across a restart (a new
settings object reading the same state_dir). Fixture feeds and a recording
post seam only - never a real network or Slack call."""

import json
from datetime import datetime, timedelta

from agentflow_loop import alert_triage as at
from agentflow_loop.alert_triage_once import NO_RUNBOOK_STATE
from tests_loop.test_alert_triage import feed, st

T0 = datetime(2026, 12, 15, 9, 0)


def _cfg(**over):
    # Recurrence thresholds out of reach: these tests are about the note only.
    return {"persist_reads": 1, "cooldown_minutes": 30,
            "recur_opens_24h": 999, "recur_opens_7d": 999, **over}


class Posts:
    def __init__(self, ok=True):
        self.sent, self.ok = [], ok

    def __call__(self, text, channel, thread):
        self.sent.append((thread, text))
        return self.ok


def _pass(tmp_path, when, rows, posts, **cfg):
    # A fresh settings object each pass: nothing carries in memory, only the
    # state file on disk - the same as the pulse's per-minute process.
    s = st(tmp_path, **_cfg(**cfg))
    return at.run(s, when, books={}, fetch=lambda: (rows, "alerts"), post=posts)


def _state(tmp_path):
    return json.loads((st(tmp_path).state_dir / at.STATE_FILE).read_text("utf-8"))


def test_repeat_re_triage_posts_the_note_once(tmp_path):
    posts = Posts()
    out = _pass(tmp_path, T0, [feed(code="AUDIT:never_seen")], posts)
    assert out["findings"][0]["slack"] == "posted"
    # Three hours of passes: cooldown expiries and count moves both re-triage.
    for i in range(1, 37):
        out = _pass(tmp_path, T0 + timedelta(minutes=5 * i),
                    [feed(code="AUDIT:never_seen", count=3 + i)], posts)
        assert out["diagnosed"] == 1
        assert out["findings"][0]["verdict"] == "unknown - no runbook"
        assert out["findings"][0]["slack"].startswith("already posted")
    assert len(posts.sent) == 1
    assert posts.sent[0][0] == "1700.1"


def test_the_marker_is_in_the_state_file_and_survives_a_restart(tmp_path):
    posts = Posts()
    _pass(tmp_path, T0, [feed(code="AUDIT:never_seen")], posts)
    mark = _state(tmp_path)[NO_RUNBOOK_STATE]["al-1"]
    assert mark == {"at": T0.isoformat(timespec="seconds"), "thread": "1700.1"}
    # "Restart": nothing but the state file is shared with the next pass.
    _pass(tmp_path, T0 + timedelta(hours=2), [feed(code="AUDIT:never_seen", count=50)],
          posts)
    assert len(posts.sent) == 1


def test_each_alert_gets_its_own_one_note(tmp_path):
    posts = Posts()
    rows = [feed(alert_id="al-a", code="AUDIT:gap_a", slack_ts="1.a"),
            feed(alert_id="al-b", code="AUDIT:gap_b", slack_ts="1.b")]
    for i in range(6):
        _pass(tmp_path, T0 + timedelta(minutes=31 * i),
              [dict(r, count=3 + i) for r in rows], posts)
    assert sorted(t for t, _ in posts.sent) == ["1.a", "1.b"]


def test_a_flap_inside_the_quiet_period_stays_silent(tmp_path):
    posts = Posts()
    row = feed(code="AUDIT:never_seen")
    _pass(tmp_path, T0, [row], posts)
    _pass(tmp_path, T0 + timedelta(minutes=1), [], posts)       # cleared
    # Back 20 minutes later, well inside the 6h warn quiet period: a flap.
    for i in range(2, 6):
        _pass(tmp_path, T0 + timedelta(minutes=20 * i), [row], posts)
    assert len(posts.sent) == 1
    assert "al-1" in _state(tmp_path)[NO_RUNBOOK_STATE]


def test_a_reopen_after_the_episode_closed_posts_once_more(tmp_path):
    posts = Posts()
    row = feed(code="AUDIT:never_seen")
    _pass(tmp_path, T0, [row], posts)
    _pass(tmp_path, T0 + timedelta(minutes=1), [], posts)       # clearing
    _pass(tmp_path, T0 + timedelta(hours=7), [], posts)         # closed (6h warn)
    assert "al-1" not in _state(tmp_path).get(NO_RUNBOOK_STATE, {})
    reopened = feed(code="AUDIT:never_seen", slack_ts="1800.2")
    for i in range(4):
        _pass(tmp_path, T0 + timedelta(hours=7, minutes=31 * (i + 1)),
              [dict(reopened, count=10 + i)], posts)
    assert [t for t, _ in posts.sent] == ["1700.1", "1800.2"]


def test_a_reopen_in_the_pass_the_quiet_period_ends_posts(tmp_path):
    # The key comes back on the very pass its quiet period completes: the
    # episode is over, so the new one gets its note.
    posts = Posts()
    row = feed(code="AUDIT:never_seen")
    _pass(tmp_path, T0, [row], posts)
    _pass(tmp_path, T0 + timedelta(minutes=1), [], posts)
    _pass(tmp_path, T0 + timedelta(hours=6, minutes=2), [row], posts)
    assert len(posts.sent) == 2


def test_a_failed_post_sets_no_marker_and_is_retried(tmp_path):
    posts = Posts(ok=False)
    _pass(tmp_path, T0, [feed(code="AUDIT:never_seen")], posts)
    assert NO_RUNBOOK_STATE not in _state(tmp_path) \
        or "al-1" not in _state(tmp_path)[NO_RUNBOOK_STATE]
    posts.ok = True
    out = _pass(tmp_path, T0 + timedelta(minutes=31),
                [feed(code="AUDIT:never_seen")], posts)
    assert out["findings"][0]["slack"] == "posted"
    _pass(tmp_path, T0 + timedelta(minutes=62), [feed(code="AUDIT:never_seen")], posts)
    assert len(posts.sent) == 2           # the failed try, then the one delivery


def test_an_alert_triaged_before_the_upgrade_is_not_posted_again(tmp_path):
    # A state file written by the old code: the row was triaged `unknown`
    # (and its note posted) but no marker exists yet.
    s = st(tmp_path)
    at._save_state(s, {"alerts": {"al-1": {
        "reads": 40, "code": "AUDIT:never_seen", "service": "sample-engine",
        "instance": "host-1", "severity": "warn", "count": 3,
        "verdict": "unknown", "triaged_at": "2026-12-15T08:00:00"}},
        "metrics": {"seen": 0, "diagnosed": 0, "real": 0, "noise": 0,
                    "unknown": 0},
        "runbook_gaps": ["AUDIT:never_seen"]})
    posts = Posts()
    out = _pass(tmp_path, T0, [feed(code="AUDIT:never_seen", count=9)], posts)
    assert out["diagnosed"] == 1 and posts.sent == []
    assert _state(tmp_path)[NO_RUNBOOK_STATE]["al-1"]["seeded"] is True


def test_an_inconclusive_unknown_row_is_not_seeded():
    # `unknown` is also the verdict of a runbook whose evidence was
    # inconclusive; an open row whose code was never a runbook gap gets no
    # marker, while the gap row beside it does.
    from agentflow_loop.alert_triage_once import prune_no_runbook
    row = {"verdict": "unknown", "triaged_at": "2026-12-15T08:00:00"}
    state = {"alerts": {"has-book": dict(row, code="AUDIT:has_book"),
                        "gap": dict(row, code="AUDIT:never_seen")},
             "runbook_gaps": ["AUDIT:never_seen"]}
    prune_no_runbook(state, {"has-book", "gap"}, {}, {}, T0)
    assert sorted(state[NO_RUNBOOK_STATE]) == ["gap"]


def test_a_flap_after_a_week_long_episode_stays_silent(tmp_path):
    # Open 8 days, longer than the 7-day backstop, then cleared, then back an
    # hour later inside the quiet period: one episode, so one note. The
    # backstop counts from the last pass the key was open, not from the post.
    posts = Posts()
    row = feed(code="AUDIT:never_seen")
    for day in range(9):
        _pass(tmp_path, T0 + timedelta(days=day), [dict(row, count=3 + day)], posts)
    open_until = T0 + timedelta(days=8)
    _pass(tmp_path, open_until + timedelta(minutes=5), [], posts)      # cleared
    _pass(tmp_path, open_until + timedelta(minutes=30), [], posts)     # clearing
    for i in range(3):
        _pass(tmp_path, open_until + timedelta(minutes=60 + 31 * i),
              [dict(row, count=20 + i)], posts)
    assert len(posts.sent) == 1
    assert "al-1" in _state(tmp_path)[NO_RUNBOOK_STATE]


def test_the_backstop_drops_a_marker_a_week_after_the_key_was_last_open():
    # Phase 3's maps stopped updating: the key is stuck in `episodes`, so the
    # closure rule never ends it. The backstop still drops it 7 days after the
    # last pass that saw it open.
    from agentflow_loop.alert_triage_once import prune_no_runbook
    state = {NO_RUNBOOK_STATE: {"k": {"at": "2026-12-01T08:00:00"}},
             "episodes": {"k": {}}}
    prune_no_runbook(state, {"k"}, {}, {}, T0)
    assert state[NO_RUNBOOK_STATE]["k"]["seen"] == T0.isoformat(timespec="seconds")
    prune_no_runbook(state, set(), {}, {}, T0 + timedelta(days=6, hours=23))
    assert "k" in state[NO_RUNBOOK_STATE]
    prune_no_runbook(state, set(), {}, {}, T0 + timedelta(days=7))
    assert state[NO_RUNBOOK_STATE] == {}


def test_an_unparseable_clearing_since_never_ends_the_episode():
    # Phase 3 reads a bad `since` as now and never closes it; the prune
    # matches, and leaves the marker to the backstop.
    from agentflow_loop.alert_triage_once import prune_no_runbook
    state = {NO_RUNBOOK_STATE: {"k": {"at": "2026-12-15T08:00:00"}},
             "clearing": {"k": {"since": "not a time", "severity": "warn"}}}
    prune_no_runbook(state, {"k"}, {}, {}, T0 + timedelta(days=3))
    assert "k" in state[NO_RUNBOOK_STATE]


def test_the_ledger_and_metrics_still_record_every_re_triage(tmp_path):
    posts = Posts()
    for i in range(3):
        _pass(tmp_path, T0 + timedelta(minutes=31 * i),
              [feed(code="AUDIT:never_seen")], posts)
    m = _state(tmp_path)["metrics"]
    assert m["diagnosed"] == 3 and m["unknown"] == 3
    assert len(posts.sent) == 1


def test_prune_tolerates_a_cfg_without_the_quiet_keys():
    # A caller-supplied cfg may omit phase 3's knobs; the prune falls back to
    # its defaults (6h warn) instead of raising and killing the pass.
    from agentflow_loop.alert_triage_once import prune_no_runbook
    state = {NO_RUNBOOK_STATE: {"k": {"at": "2026-12-15T08:00:00"}},
             "clearing": {"k": {"since": "2026-12-15T08:00:00", "severity": "warn"}}}
    prune_no_runbook(state, {"k"}, {}, {}, T0)
    assert "k" in state[NO_RUNBOOK_STATE]                 # 1h in: a flap
    prune_no_runbook(state, {"k"}, {}, {}, T0 + timedelta(hours=6))
    assert state[NO_RUNBOOK_STATE] == {}                  # 7h in: closed
