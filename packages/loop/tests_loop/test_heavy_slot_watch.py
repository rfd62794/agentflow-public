"""heavy_slot_watch: the doctor row for a monopolising heavy-test slot holder.

Each slot's `.info` sidecar already records {pid, at, verb}; nothing read it,
so pid 16228 held the machine's one slot for two days on 2026-11-15/16
invisible. doctor_checks turns a hold past `hold_warn_s` into a warning row
naming pid, verb and - when the verb maps to a live ledger request - the
request's age. Fabricated sidecars only; no real locks or processes.
"""

import json
import time
from types import SimpleNamespace

from agentflow_loop import heavy_slot_watch, heavy_test_slot, os_file_lock


def _settings(state_dir, *, enabled=True, slots=1, warn=90 * 60, verify_lane=None):
    cfg = {"heavy_slot": {"enabled": enabled, "slots": slots,
                          "hold_warn_s": warn}}
    return SimpleNamespace(state_dir=state_dir, verify=cfg,
                           verify_lane=verify_lane)


def _info(state_dir, index, *, pid=16228, at, verb="verify work feat"):
    path = os_file_lock.info_path(heavy_test_slot.slot_path(state_dir, index))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"pid": pid, "at": at, "verb": verb}),
                    encoding="utf-8")
    return path


class FakeLedger:
    def __init__(self, records=()):
        self.records = [dict(r) for r in records]

    def read(self):
        return list(self.records)


def test_no_slot_configured_or_no_state_dir_reports_nothing(tmp_path):
    assert heavy_slot_watch.doctor_checks(
        _settings(tmp_path, enabled=False)) == []
    assert heavy_slot_watch.doctor_checks(
        SimpleNamespace(state_dir=None, verify={})) == []


def test_a_fresh_holder_is_quiet(tmp_path, monkeypatch):
    now = time.time()
    _info(tmp_path, 0, at=now - 300)
    rows = heavy_slot_watch.doctor_checks(
        _settings(tmp_path), now=now, pid_alive=lambda p: True)
    assert rows == []


def test_a_held_slot_names_pid_and_verb(tmp_path):
    now = time.time()
    _info(tmp_path, 0, at=now - 142 * 60)
    rows = heavy_slot_watch.doctor_checks(
        _settings(tmp_path), now=now, pid_alive=lambda p: True)
    assert rows == [(False, "heavy test slot held 142m by pid 16228 "
                            "(verify work feat)")]


def test_a_dead_holder_is_not_a_warning(tmp_path):
    now = time.time()
    _info(tmp_path, 0, at=now - 200 * 60)
    rows = heavy_slot_watch.doctor_checks(
        _settings(tmp_path), now=now, pid_alive=lambda p: False)
    assert rows == []


def test_missing_and_half_written_sidecars_never_raise(tmp_path):
    # nothing on disk at all
    assert heavy_slot_watch.doctor_checks(_settings(tmp_path)) == []
    # a lock's sidecar half-written (the writer is mid-replace)
    path = os_file_lock.info_path(heavy_test_slot.slot_path(tmp_path, 0))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{half", encoding="utf-8")
    assert heavy_slot_watch.doctor_checks(_settings(tmp_path)) == []
    # a sidecar with no pid or timestamp
    path.write_text(json.dumps({"verb": "x"}), encoding="utf-8")
    assert heavy_slot_watch.doctor_checks(_settings(tmp_path)) == []


def test_a_holder_matching_a_live_request_names_its_age(tmp_path, monkeypatch):
    """The row adds `request vr-... filed Nd ago` when the holder's verb maps
    to an open (or claimed) ledger request for that repo/branch - the
    12-day-old request the slot starvation hid."""
    from agentflow_loop import verify_lane
    now = time.time()
    _info(tmp_path, 0, at=now - 200 * 60,
          verb="verify AgentFlow strict-pools-and-tower-names-1")
    ledger = FakeLedger([
        {"type": "request", "id": "vr-old", "repo": "AgentFlow",
         "branch": "strict-pools-and-tower-names-1", "sha": "a" * 40,
         "requester": "devin",
         "requested_at": "2025-12-28T00:00:00+00:00",
         "origin_at": "2025-12-28T00:00:00+00:00"},
        # an answered request on the same branch is not the live one
        {"type": "request", "id": "vr-done", "repo": "AgentFlow",
         "branch": "strict-pools-and-tower-names-1", "sha": "b" * 40,
         "requester": "devin", "requested_at": "2025-12-20T00:00:00+00:00"},
        {"type": "result", "id": "vr-done", "outcome": "safe"},
    ])
    monkeypatch.setattr(verify_lane, "default_ledger", lambda settings: ledger)
    from datetime import datetime, timezone
    age_days = (now - datetime(2025, 12, 28, tzinfo=timezone.utc).timestamp()) / 86400
    rows = heavy_slot_watch.doctor_checks(
        _settings(tmp_path), now=now, pid_alive=lambda p: True)
    assert len(rows) == 1 and rows[0][0] is False
    row = rows[0][1]
    assert "held 200m by pid 16228" in row
    assert "pid 16228 (verify AgentFlow strict-pools-and-tower-names-1)" in row
    assert f"request vr-old filed {age_days:.1f}d ago" in row


def test_no_matching_request_omits_the_age_never_raises(tmp_path, monkeypatch):
    from agentflow_loop import verify_lane
    now = time.time()
    _info(tmp_path, 0, at=now - 200 * 60, verb="verify work feat")
    # ledger unreachable: the row simply omits the request clause
    monkeypatch.setattr(verify_lane, "default_ledger",
                        lambda settings: (_ for _ in ()).throw(RuntimeError("x")))
    rows = heavy_slot_watch.doctor_checks(
        _settings(tmp_path), now=now, pid_alive=lambda p: True)
    assert rows == [(False, "heavy test slot held 200m by pid 16228 "
                            "(verify work feat)")]


def test_hold_warn_s_is_configurable_and_malformed_safe(tmp_path):
    for raw, want in ((120, 120.0), ("300", 300.0), ("bad", 5400.0),
                      (None, 5400.0)):
        cfg = {"heavy_slot": {"hold_warn_s": raw}}
        assert heavy_slot_watch.hold_warn_s(
            SimpleNamespace(verify=cfg)) == want
