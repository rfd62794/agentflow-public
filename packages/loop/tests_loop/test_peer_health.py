"""peer_health.PeerHealth: the per-peer probe backoff ledger (peer_health.json).

A dead peer costs a full probe timeout per beat; the ledger remembers the last
result per URL and doubles the wait per consecutive failure (capped), so the
pulse pays one timeout per window instead of one per beat. All clocks are
injected - no sleeps, no network.
"""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

from agentflow_loop import peer_health

NOW = datetime(2026, 10, 8, 16, 0)
URL = "http://100.64.10.2:8788"


def s(tmp_path, **kw):
    sd = tmp_path / "state"
    sd.mkdir(parents=True, exist_ok=True)
    base = dict(state_dir=sd, collective={})
    base.update(kw)
    return SimpleNamespace(**base)


def test_an_unknown_peer_is_always_probed(tmp_path):
    health = peer_health.PeerHealth(s(tmp_path))
    assert health.should_probe(URL, NOW)


def test_a_failed_probe_backs_off_until_the_window_passes(tmp_path):
    health = peer_health.PeerHealth(s(tmp_path))
    health.record(URL, False, NOW)
    assert not health.should_probe(URL, NOW + timedelta(seconds=599))
    assert health.should_probe(URL, NOW + timedelta(seconds=600))


def test_a_success_resets_the_backoff(tmp_path):
    health = peer_health.PeerHealth(s(tmp_path))
    health.record(URL, False, NOW)
    health.record(URL, True, NOW + timedelta(seconds=600))
    assert health.should_probe(URL, NOW + timedelta(seconds=600))
    # ...and a later failure starts the streak at the base window again
    health.record(URL, False, NOW + timedelta(seconds=601))
    assert not health.should_probe(URL, NOW + timedelta(seconds=601 + 599))


def test_consecutive_failures_double_the_window_and_cap_at_an_hour(tmp_path):
    health = peer_health.PeerHealth(s(tmp_path))
    t = NOW
    for window in (600, 1200, 2400, 3600, 3600):
        health.record(URL, False, t)
        assert not health.should_probe(URL, t + timedelta(seconds=window - 1))
        assert health.should_probe(URL, t + timedelta(seconds=window))
        t += timedelta(seconds=window)


def test_a_zero_peer_backoff_s_switches_backoff_off(tmp_path):
    health = peer_health.PeerHealth(
        s(tmp_path, collective={"peer_backoff_s": 0}))
    health.record(URL, False, NOW)
    assert health.should_probe(URL, NOW)


def test_the_ledger_is_persisted_and_survives_a_reload(tmp_path):
    st = s(tmp_path)
    peer_health.PeerHealth(st).record(URL, False, NOW)
    data = json.loads((st.state_dir / "peer_health.json").read_text(encoding="utf-8"))
    entry = data["peers"][URL]
    assert entry["ok"] is False and entry["failures"] == 1
    # a fresh PeerHealth (a new pulse process) sees the same backoff
    assert not peer_health.PeerHealth(st).should_probe(
        URL, NOW + timedelta(seconds=60))


def test_backoff_note_names_since_and_next_probe(tmp_path):
    health = peer_health.PeerHealth(s(tmp_path))
    health.record(URL, False, NOW)
    note = health.backoff_note(URL)
    assert note == (f"unreachable since {NOW.isoformat(timespec='seconds')} "
                    f"(next probe {(NOW + timedelta(seconds=600)).isoformat(timespec='seconds')})")


def test_since_is_the_first_failure_of_the_streak(tmp_path):
    health = peer_health.PeerHealth(s(tmp_path))
    health.record(URL, False, NOW)
    health.record(URL, False, NOW + timedelta(seconds=600))
    note = health.backoff_note(URL)
    assert f"since {NOW.isoformat(timespec='seconds')}" in note
    nxt = (NOW + timedelta(seconds=600 + 1200)).isoformat(timespec="seconds")
    assert f"next probe {nxt}" in note


def test_a_corrupt_or_missing_ledger_probes_normally(tmp_path):
    st = s(tmp_path)
    (st.state_dir / "peer_health.json").write_text("{not json", encoding="utf-8")
    assert peer_health.PeerHealth(st).should_probe(URL, NOW)


def test_a_record_without_a_state_dir_is_a_noop():
    health = peer_health.PeerHealth(SimpleNamespace(state_dir=None))
    health.record(URL, False, NOW)                       # nothing to write to
    assert health.should_probe(URL, NOW)


def test_the_backoff_row_reports_once_per_window_per_emit_path(tmp_path):
    """report_backoff is the once-per-window emit permit for the "unreachable
    since" row: True the first time each emit path reports the outage inside
    the window, False afterwards - the row is a finding, not a per-beat echo.
    The marks are per site: doctor.checks drops fastpath_checks' copy of the
    row, so its mark must not silence the peer_status_checks row that
    surfaces."""
    health = peer_health.PeerHealth(s(tmp_path))
    health.record(URL, False, NOW)
    assert health.report_backoff(URL, NOW + timedelta(seconds=60),
                                 site="peer_status_checks")
    assert not health.report_backoff(URL, NOW + timedelta(seconds=120),
                                     site="peer_status_checks")
    assert not health.report_backoff(URL, NOW + timedelta(seconds=599),
                                     site="peer_status_checks")
    # the other emit path's mark is independent of the first
    assert health.report_backoff(URL, NOW + timedelta(seconds=120),
                                 site="fastpath_checks")
    assert not health.report_backoff(URL, NOW + timedelta(seconds=121),
                                     site="fastpath_checks")


def test_the_backoff_row_re_arms_on_a_fresh_failure_and_clears_on_recovery(tmp_path):
    """A window expires, the re-probe fails again: record() rewrites the entry,
    so the standing row goes out once for the new window too. A recovered peer
    is simply not backed off - a permit is trivially granted and never hides
    a real probe result."""
    health = peer_health.PeerHealth(s(tmp_path))
    health.record(URL, False, NOW)
    assert health.report_backoff(URL, NOW + timedelta(seconds=1), site="peer_status_checks")
    assert not health.report_backoff(URL, NOW + timedelta(seconds=2), site="peer_status_checks")
    health.record(URL, False, NOW + timedelta(seconds=600))   # the re-probe failed
    assert health.report_backoff(URL, NOW + timedelta(seconds=601), site="peer_status_checks")
    health.record(URL, True, NOW + timedelta(seconds=1800))   # the peer is back
    assert health.report_backoff(URL, NOW + timedelta(seconds=1801), site="peer_status_checks")


def test_report_backoff_marks_are_persisted(tmp_path):
    st = s(tmp_path)
    peer_health.PeerHealth(st).record(URL, False, NOW)
    peer_health.PeerHealth(st).report_backoff(URL, NOW + timedelta(seconds=1),
                                              site="peer_status_checks")
    data = json.loads((st.state_dir / "peer_health.json").read_text(encoding="utf-8"))
    assert data["peers"][URL]["reported"]["peer_status_checks"] == \
        (NOW + timedelta(seconds=1)).isoformat(timespec="seconds")
    # a fresh PeerHealth (a new pulse process) sees the emit already happened
    assert not peer_health.PeerHealth(st).report_backoff(
        URL, NOW + timedelta(seconds=2), site="peer_status_checks")
