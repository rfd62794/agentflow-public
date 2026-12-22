"""mailbox_stats: the three counters /health reports and doctor renders
(Mailbox_Lag_And_Health_Directive) - mint rate from the mid's ULID time, the
admitted-old count (the re-admission burst signature), the per-actor backlog,
and the stats row doctor prints per hub."""

from datetime import datetime, timezone
from types import SimpleNamespace

from agentflow_loop import mailbox_stats

NOW = datetime(2026, 10, 10, 12, 0, tzinfo=timezone.utc)

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def _mid(iso: str) -> str:
    """A mid (<ULID>-<install>) minted at `iso` - deterministic so the stats
    tests place a message's mint time exactly."""
    ms = int(datetime.fromisoformat(iso).timestamp() * 1000)
    out = []
    for _ in range(10):
        out.append(_CROCKFORD[ms & 31])
        ms >>= 5
    return "".join(reversed(out)) + "0" * 16 + "-test"


def _msg(at: str, mid: str = "", to: str = "devin", id: int = 0) -> dict:
    m = {"at": at, "from": "x", "to": to, "text": "t", "id": id}
    if mid:
        m["mid"] = mid
    return m


def test_stats_ids_per_min_counts_by_mid_mint_time_inside_the_window():
    """Mint time, not `at`: a re-admitted record counts when it lands."""
    msgs = [
        _msg("2026-10-10T11:55:00+00:00", mid=_mid("2026-10-10T11:55:00+00:00"), id=9),
        _msg("2026-09-25T10:00:00+00:00", mid=_mid("2026-10-10T11:58:00+00:00"), id=10),
        _msg("2026-10-10T11:00:00+00:00", mid=_mid("2026-10-10T11:00:00+00:00"), id=3),
    ]
    assert mailbox_stats.ids_per_min(msgs, NOW, window_min=10) == 0.2


def test_stats_ids_per_min_falls_back_to_id_deltas_without_a_mid():
    """A no-mid message cannot be timed; an id inside the window's id span
    (ids are sequential) arrived inside the window."""
    msgs = [
        _msg("t", mid=_mid("2026-10-10T11:55:00+00:00"), id=9),
        _msg("t", id=10),                                     # between the in-window ids
        _msg("t", mid=_mid("2026-10-10T11:59:00+00:00"), id=11),
        _msg("t", id=2),                                      # older: does not count
    ]
    assert mailbox_stats.ids_per_min(msgs, NOW, window_min=10) == 0.3
    assert mailbox_stats.ids_per_min([_msg("t", id=2)], NOW) == 0.0


def test_stats_admitted_old_counts_a_record_dated_days_before_its_mid():
    """A stored message whose `at` trails its mid's mint time by >6 h was
    re-admitted old - the 939-message burst signature of 2026-10-10."""
    burst = _msg("2026-10-07T10:00:00+00:00",                 # 3 days before its mid
                 mid=_mid("2026-10-10T10:00:00+00:00"))
    fresh = _msg("2026-10-10T11:30:00+00:00",
                 mid=_mid("2026-10-10T11:31:00+00:00"))
    assert mailbox_stats.admitted_old([burst, fresh], NOW) == 1
    # a mid-less record mints its mid at admit: measured against `now`
    assert mailbox_stats.looks_admitted_old(_msg("2026-09-25T10:00:00+00:00"), NOW)
    assert not mailbox_stats.looks_admitted_old(_msg("2026-10-10T11:30:00+00:00"), NOW)


def test_stats_backlog_by_actor_counts_the_last_24h_per_to():
    msgs = [
        _msg("2026-10-10T06:00:00+00:00", to="devin"),
        _msg("2026-10-10T07:00:00+00:00", to="devin"),
        _msg("2026-10-10T08:00:00+00:00", to="all"),
        _msg("2026-10-09T08:00:00+00:00", to="devin"),        # >24h by `at`: out
    ]
    assert mailbox_stats.backlog_by_actor(msgs, NOW) == {"devin": 2, "all": 1}


def test_stats_line_renders_the_health_payload_fields():
    line = mailbox_stats.stats_line({"ids_per_min": 0.4, "admitted_old": 2,
                                     "backlog_by_actor": {"devin": 3, "all": 1}})
    assert line == "0.4/min, 2 old admitted, backlog all=1, devin=3"
    assert mailbox_stats.stats_line({"ids_per_min": 0.0, "admitted_old": 0,
                                     "backlog_by_actor": {}}) == "0/min, 0 old admitted"


def test_doctor_stats_row_absent_for_old_hub(tmp_path):
    """A hub whose /health predates the stats fields prints nothing extra; one
    that carries them gets the one-line row."""
    from agentflow_loop import doctor
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[mailbox]\nhub_urls = ["http://h:8789"]\n', encoding="utf-8")
    s = SimpleNamespace(source=cfg, state_dir=tmp_path / "state")
    lines = [t for _ok, t in
             doctor.mailbox_checks(s, probe=lambda h: (True, "answers", {}))]
    assert not any("old admitted" in t for t in lines)
    payload = {"ids_per_min": 0.4, "admitted_old": 2, "backlog_by_actor": {"devin": 3}}
    lines = [t for _ok, t in
             doctor.mailbox_checks(s, probe=lambda h: (True, "answers", payload))]
    assert ("mailbox hub http://h:8789: 0.4/min, 2 old admitted, backlog devin=3"
            in lines)
