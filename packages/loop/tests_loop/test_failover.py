"""failover: the per-install coordinator lease (pipeline-v2 spec 4.E).

Fakes only - never a real hub, never time.sleep, every clock injected. The
presence rows are mailbox_client.presence()'s own shape, exactly as D2's
Store.presence() returns them.
"""
from datetime import datetime, timezone
from types import SimpleNamespace

from agentflow_loop import failover, tick
from directive_queue_mcp import config as qconfig, queue_block

NOW = datetime(2026, 9, 28, 10, 0, tzinfo=timezone.utc)
ONE = ("tower-b",)      # beat tests watch a single install so "one mail" is exact


def _settings(tmp_path, name="tower-b", tick_minutes=30):
    sd = tmp_path / "state"
    return SimpleNamespace(name=name, state_dir=sd, tick_minutes=tick_minutes,
                           log_file=sd / "agentflow.log")


def _row(install, entity="robert-claude-tower", actor="robert", kind="overseer"):
    return {"entity": entity, "actor": actor, "install": install, "kind": kind,
            "capabilities": [], "hello_at": "2026-09-28T09:55:00+00:00",
            "lease_expires_at": "2026-09-28T10:00:00+00:00"}


def _seams(rows=(), err=None):
    sent = []
    seams = SimpleNamespace(presence=lambda: (list(rows), err),
                            send_mail=lambda actor, text: sent.append((actor, text)))
    return seams, sent


def _quiet(monkeypatch, delegate=False):
    """One watched install, the log line captured, the delegate gate pinned."""
    logged = []
    monkeypatch.setattr(failover, "known_installs", lambda: ONE)
    monkeypatch.setattr(tick, "_log", lambda s, line: logged.append(line))
    monkeypatch.setattr(qconfig, "delegate_enabled", lambda env=None: delegate)
    return logged


# --- 1. a live overseer row names its install ---------------------------------


def test_a_live_overseer_row_marks_its_install_held():
    states = failover.lease_states([_row("tower-b")], ONE, {})
    assert states["tower-b"] == failover.LeaseState(
        "tower-b", True, "robert-claude-tower", 0)


def test_the_holder_falls_back_to_the_actor_name():
    states = failover.lease_states([_row("tower-b", entity="")], ONE, {})
    assert states["tower-b"].holder == "robert"


# --- 2. a missing row counts a miss; a worker row is not an overseer ----------


def test_a_missing_row_counts_one_more_miss():
    states = failover.lease_states([], ONE, {"tower-b": {"misses": 2}})
    assert states["tower-b"] == failover.LeaseState("tower-b", False, None, 3)


def test_a_worker_row_for_the_install_is_not_its_overseer_lease():
    states = failover.lease_states([_row("tower-b", kind="worker")], ONE, {})
    assert states["tower-b"] == failover.LeaseState("tower-b", False, None, 1)


# --- 3. the decision table ------------------------------------------------------


def test_decide_grace_stays_home_while_under_n_beats():
    st = {"tower-b": failover.LeaseState("tower-b", False, None, 2)}
    d = failover.decide(st, any_overseer_live=False, delegate_enabled=False)
    assert d["tower-b"].authority == failover.AUTHORITY_HOME
    assert "grace" in d["tower-b"].reason


def test_decide_lapsed_with_a_live_peer_is_a_takeover():
    st = {"tower-b": failover.LeaseState("tower-b", False, None, 3)}
    d = failover.decide(st, any_overseer_live=True, delegate_enabled=False)
    assert d["tower-b"].authority == failover.AUTHORITY_TAKEOVER


def test_decide_lapsed_with_nobody_live_is_the_bounded_stand_in():
    st = {"tower-b": failover.LeaseState("tower-b", False, None, 3)}
    d = failover.decide(st, any_overseer_live=False, delegate_enabled=True)
    assert d["tower-b"].authority == failover.AUTHORITY_STAND_IN
    assert d["tower-b"].holder == "claude-overseer/devin-overseer/agy-overseer"
    assert set(failover.STAND_IN_ACTORS) <= queue_block.DELEGATE_ACTORS


def test_decide_lapsed_with_nobody_live_and_no_delegate_is_none():
    st = {"tower-b": failover.LeaseState("tower-b", False, None, 3)}
    d = failover.decide(st, any_overseer_live=False, delegate_enabled=False)
    assert d["tower-b"].authority == failover.AUTHORITY_NONE


def test_decide_live_is_home_under_everything_else():
    st = {"tower-b": failover.LeaseState("tower-b", True, "robert-claude-tower", 0)}
    d = failover.decide(st, any_overseer_live=False, delegate_enabled=True)
    assert d["tower-b"].authority == failover.AUTHORITY_HOME
    assert d["tower-b"].holder == "robert-claude-tower"


# --- 4. beat announces only on an authority change ------------------------------


def test_beat_announces_exactly_once_at_the_lapse(tmp_path, monkeypatch):
    logged = _quiet(monkeypatch)
    s = _settings(tmp_path)
    seams, sent = _seams([])                       # hub answers, zero live rows
    failover.beat(s, seams=seams, now=NOW)         # miss 1: grace
    failover.beat(s, seams=seams, now=NOW)         # miss 2: grace
    assert sent == [] and logged == []
    failover.beat(s, seams=seams, now=NOW)         # miss 3: home -> none
    assert len(sent) == 1 and len(logged) == 1
    assert "tower-b" in sent[0][1] and "none" in sent[0][1]
    failover.beat(s, seams=seams, now=NOW)         # same decision: silent
    assert len(sent) == 1 and len(logged) == 1


# --- 5. the hand-back is announced once ------------------------------------------


def test_beat_announces_the_hand_back_once(tmp_path, monkeypatch):
    logged = _quiet(monkeypatch)
    s = _settings(tmp_path)
    failover._save_beats(s.state_dir, {"tower-b": {
        "misses": 9, "authority": failover.AUTHORITY_TAKEOVER,
        "holder": "robert-claude-laptop", "updated_at": NOW.isoformat()}})
    seams, sent = _seams([_row("tower-b")])
    out = failover.beat(s, seams=seams, now=NOW)
    assert out == [failover.FailoverDecision("tower-b", failover.AUTHORITY_HOME,
                                             "robert-claude-tower", "live")]
    assert len(sent) == 1 and len(logged) == 1
    assert "own overseer is back" in sent[0][1] and "takeover" in sent[0][1]
    failover.beat(s, seams=seams, now=NOW)         # still home: silent
    assert len(sent) == 1 and len(logged) == 1


def test_beat_announces_the_takeover_text_when_a_peer_covers(tmp_path, monkeypatch):
    logged = _quiet(monkeypatch)
    s = _settings(tmp_path)
    failover._save_beats(s.state_dir, {"tower-b": {
        "misses": 2, "authority": failover.AUTHORITY_HOME, "holder": None,
        "updated_at": NOW.isoformat()}})
    peer = _row("personal-laptop", entity="robert-claude-laptop")
    seams, sent = _seams([peer])                   # a live peer, none for us
    out = failover.beat(s, seams=seams, now=NOW)   # miss 3 + peer live -> takeover
    assert out[0].authority == failover.AUTHORITY_TAKEOVER
    assert len(sent) == 1 and len(logged) == 1
    assert "a peer overseer" in sent[0][1]


# --- 6. a presence failure is a missed beat, never a crash -----------------------


def test_a_presence_failure_counts_a_miss_and_never_raises(tmp_path, monkeypatch):
    _quiet(monkeypatch)
    s = _settings(tmp_path)
    seams, _ = _seams([], err="hub unreachable")
    failover.beat(s, seams=seams, now=NOW)
    assert failover._load_beats(s.state_dir)["tower-b"]["misses"] == 1
    failover.beat(s, seams=seams, now=NOW)
    assert failover._load_beats(s.state_dir)["tower-b"]["misses"] == 2


# --- 7. doctor_rows renders the last saved state ---------------------------------


def test_doctor_rows_render_the_saved_beat_state(tmp_path):
    s = _settings(tmp_path, tick_minutes=10)
    failover._save_beats(s.state_dir, {
        "tower-b": {"misses": 5, "authority": "stand-in",
                       "holder": "devin-overseer", "updated_at": NOW.isoformat()},
        "personal-laptop": {"misses": 0, "authority": "home",
                            "holder": "robert-claude-laptop", "updated_at": NOW.isoformat()},
        "cleanroom": {"misses": 3, "authority": "none",
                      "holder": None, "updated_at": NOW.isoformat()}})
    rows = failover.doctor_rows(s)

    def row_for(install):
        return next((ok, m) for ok, m in rows if f"lease: {install} " in m)

    assert row_for("tower-b") == \
        (True, "coordinator lease: tower-b held by devin-overseer / lapsed 50m")
    assert row_for("personal-laptop") == \
        (True, "coordinator lease: personal-laptop held by robert-claude-laptop / lapsed 0m")
    ok, msg = row_for("cleanroom")                 # authority "none" is the only fail
    assert ok is False and "held by nobody / lapsed 30m" in msg


def test_doctor_rows_with_no_saved_state_reports_home_for_every_install(tmp_path):
    s = _settings(tmp_path)
    rows = failover.doctor_rows(s)
    assert len(rows) == len(failover.known_installs())
    for ok, msg in rows:
        assert ok and "held by this install's own overseer / lapsed 0m" in msg


# --- 8. the install set is the queue's own - drift guard -------------------------


def test_known_installs_is_the_queues_own_fixed_set():
    assert failover.known_installs() == tuple(queue_block.INSTALL_SUFFIXES)
