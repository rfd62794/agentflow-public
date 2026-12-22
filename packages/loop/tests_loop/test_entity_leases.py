"""Multi-instance IDE overseer B: entity-row/entity-signal/entity-child action
leases over the shared claims.json namespace, handoff between live entities,
and the resident driver's driver-signal consumption (spec
docs/superpowers/specs/2026-10-07-multi-instance-ide-overseer-design.md §8/§10).

The driver-level tests reuse test_overseer_driver's fake ACP peer - the real
devin binary never runs in tests."""

import argparse
import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agentflow_loop import entity_leases as el
from agentflow_loop import leases
from agentflow_loop import overseer_entities as oe
from tests_loop.test_overseer_driver import (_NOW, _driver, _events, _prompts,
                                            _seams, _write_fake)


def _session(state_dir, entity, *, expires_in_s=300, functional_role="triage"):
    """A session.json in the shape hello() stamps it; lease_expires_at is the
    entity's presence-lease record handoff checks."""
    now = datetime.now(timezone.utc)
    return oe.write_session(state_dir, {
        "entity": entity, "functional_role": functional_role,
        "auth_role": "worker", "actor": "devin-tower",
        "install": "tower-b", "agent_id": "01JABCDEF",
        "cursor_name": "devin-tower-JABCDEF",
        "hello_at": now.isoformat(timespec="seconds"),
        "lease_expires_at": (now + timedelta(seconds=expires_in_s))
                            .isoformat(timespec="seconds")})


def _entry(kind, key, holder, ttl_s=60, claimed=None, expires=None):
    now = time.time()
    return {"kind": kind, "key": key, "holder": holder, "ttl_s": ttl_s,
            "claimed_at": now if claimed is None else claimed,
            "expires_at": now + ttl_s if expires is None else expires}


def test_claim_round_trips_and_blocks_a_second_holder(tmp_path):
    sd = tmp_path / "state"
    assert el.claim_entity_row(sd, "triage-tower-a1", "AgentFlow", "Foo.md")
    entry = leases.load(sd)["entity-row:AgentFlow/Foo.md"]
    assert entry["holder"] == "triage-tower-a1"
    assert entry["kind"] == "entity-row" and entry["key"] == "AgentFlow/Foo.md"
    # a second entity loses while the lease is live
    assert not el.claim_entity_row(sd, "review-tower-b2", "AgentFlow", "Foo.md")
    # release is holder-only
    assert not el.release_entity_lease(sd, "review-tower-b2",
                                       "entity-row", "AgentFlow/Foo.md")
    assert el.release_entity_lease(sd, "triage-tower-a1",
                                   "entity-row", "AgentFlow/Foo.md")
    assert "entity-row:AgentFlow/Foo.md" not in leases.load(sd)
    # and the loser can take it once free
    assert el.claim_entity_row(sd, "review-tower-b2", "AgentFlow", "Foo.md")


def test_lease_keys_use_the_spec_spelling(tmp_path):
    sd = tmp_path / "state"
    assert el.claim_entity_row(sd, "e1", "R", "F.md")
    assert el.claim_entity_signal(sd, "e1", "tower-b")
    assert el.claim_entity_child(sd, "e1", "R", "F.md")
    assert set(leases.load(sd)) == {"entity-row:R/F.md",
                                    "entity-signal:tower-b",
                                    "entity-child:R/F.md"}


def test_reclaim_by_the_same_holder_renews_in_place(tmp_path):
    sd = tmp_path / "state"
    assert el.claim_entity_row(sd, "e1", "R", "F.md", ttl_s=120)
    first = leases.load(sd)["entity-row:R/F.md"]
    assert el.claim_entity_row(sd, "e1", "R", "F.md", ttl_s=600)
    second = leases.load(sd)["entity-row:R/F.md"]
    assert second["claimed_at"] == first["claimed_at"]   # renew keeps the stamp
    assert second["expires_at"] > first["expires_at"]
    assert second["ttl_s"] == 600


def test_ttl_clamps_to_the_claims_ceiling(tmp_path):
    sd = tmp_path / "state"
    assert el.claim_entity_signal(sd, "e1", "tower-b", ttl_s=10 ** 9)
    entry = leases.load(sd)["entity-signal:tower-b"]
    assert entry["expires_at"] - entry["claimed_at"] == leases.MAX_TTL_S
    assert el.claim_entity_row(sd, "e1", "R", "F.md", ttl_s=0)
    assert leases.load(sd)["entity-row:R/F.md"]["ttl_s"] == 1


def test_expired_leases_drop_on_read_and_free_the_key(tmp_path):
    sd = tmp_path / "state"
    stale = {"entity-row:R/F.md": _entry("entity-row", "R/F.md", "e1",
                                         expires=time.time() - 1)}
    assert leases.save(sd, stale)
    assert leases.load(sd) == {}
    on_disk = json.loads(leases.claims_path(sd).read_text(encoding="utf-8"))
    assert on_disk == {}                                   # the file shrank too
    # an expired lease never blocks a new holder
    assert el.claim_entity_row(sd, "e2", "R", "F.md")


def test_handoff_moves_row_and_child_leases_only(tmp_path):
    sd = tmp_path / "state"
    src, dst = "triage-tower-a1", "review-tower-b2"
    _session(sd, dst)
    assert el.claim_entity_row(sd, src, "R", "A.md")
    assert el.claim_entity_child(sd, src, "R", "B.md")
    assert el.claim_entity_signal(sd, src, "tower-b")
    # driver-signal belongs to the resident driver, not to the entity
    leases.save(sd, {**leases.load(sd),
                     "driver-signal:tower-b": _entry("driver-signal",
                                                        "tower-b",
                                                        "devin-overseer")})
    assert el.handoff_entity_leases(sd, src, dst) == 2
    held = leases.load(sd)
    assert held["entity-row:R/A.md"]["holder"] == dst
    assert held["entity-child:R/B.md"]["holder"] == dst
    assert held["entity-signal:tower-b"]["holder"] == src
    assert held["driver-signal:tower-b"]["holder"] == "devin-overseer"


def test_handoff_refuses_a_target_without_a_live_presence_lease(tmp_path):
    sd = tmp_path / "state"
    src = "triage-tower-a1"
    assert el.claim_entity_row(sd, src, "R", "A.md")
    with pytest.raises(el.EntityLeaseError, match="presence"):
        el.handoff_entity_leases(sd, src, "ghost-tower-zz")     # never hello'd
    _session(sd, "stale-tower-zz", expires_in_s=-5)             # lapsed hello
    with pytest.raises(el.EntityLeaseError, match="presence"):
        el.handoff_entity_leases(sd, src, "stale-tower-zz")
    # nothing moved
    assert leases.load(sd)["entity-row:R/A.md"]["holder"] == src


def test_take_driver_signal_consumes_an_entity_signal_once(tmp_path):
    sd = tmp_path / "state"
    assert el.take_driver_signal(sd, "tower-b", "devin-overseer") is None
    assert el.claim_entity_signal(sd, "triage-tower-a1", "tower-b")
    sig = el.take_driver_signal(sd, "tower-b", "devin-overseer")
    assert sig["holder"] == "triage-tower-a1"
    held = leases.load(sd)
    assert held["driver-signal:tower-b"]["holder"] == "devin-overseer"
    assert held["driver-signal:tower-b"]["signaled_by"] == "triage-tower-a1"
    # while the driver's marker is live a second read is "no change"
    assert el.take_driver_signal(sd, "tower-b", "devin-overseer") is None


def test_take_driver_signal_reconsumes_after_its_marker_expires(tmp_path):
    sd = tmp_path / "state"
    now = time.time()
    leases.save(sd, {
        "entity-signal:tower-b": _entry("entity-signal", "tower-b",
                                           "triage-tower-a1"),
        "driver-signal:tower-b": _entry("driver-signal", "tower-b",
                                           "devin-overseer",
                                           expires=now - 1)})   # stale marker
    sig = el.take_driver_signal(sd, "tower-b", "devin-overseer")
    assert sig["holder"] == "triage-tower-a1"


def test_simultaneous_entity_signals_coalesce_to_the_first(tmp_path):
    """entity-signal:<install> is one slot - the second claimer gets False (the
    spec's "coalesced into signal from <entity>") and the driver consumes the
    winner's entry."""
    sd = tmp_path / "state"
    assert el.claim_entity_signal(sd, "triage-tower-a1", "tower-b")
    assert not el.claim_entity_signal(sd, "review-tower-b2", "tower-b")
    sig = el.take_driver_signal(sd, "tower-b", "devin-overseer")
    assert sig["holder"] == "triage-tower-a1"                    # first lease wins


def test_entity_signal_drives_a_beat_with_entity_attribution(tmp_path):
    """A pending entity-signal wakes the driver ahead of its cadence; the beat
    event names the signaling entity and its session's functional_role."""
    fake, out = _write_fake(tmp_path), tmp_path / "req.jsonl"
    driver = _driver(tmp_path, _seams(fake, out, signal=lambda: {}))
    entity = "triage-tower-a1b2c3"
    _session(driver.settings.state_dir, entity)
    assert el.claim_entity_signal(driver.settings.state_dir, entity,
                                  driver.settings.name)
    try:
        # cadence says "not yet" - only the entity signal can explain this beat
        driver.state["next_beat"] = (_NOW + timedelta(hours=1)).isoformat()
        assert driver.step(_NOW) == "beat"
        beat = [e for e in _events(driver.settings) if e["kind"] == "beat"][-1]
        assert beat["signaled_by"] == entity
        assert beat["functional_role"] == "triage"
        assert f"entity signal from {entity}" in _prompts(out)[-1]
        held = leases.load(driver.settings.state_dir)
        ck = f"driver-signal:{driver.settings.name}"
        assert held[ck]["holder"] == "devin-overseer"
    finally:
        driver.close()


def test_a_consumed_signal_is_not_re_beat_while_the_marker_lives(tmp_path):
    """The driver-signal marker coalesces at the driver level too: while it is
    live a step does not consume the still-live entity signal again."""
    fake, out = _write_fake(tmp_path), tmp_path / "req.jsonl"
    driver = _driver(tmp_path, _seams(fake, out, signal=lambda: {}))
    entity = "triage-tower-a1b2c3"
    _session(driver.settings.state_dir, entity)
    el.claim_entity_signal(driver.settings.state_dir, entity, driver.settings.name)
    try:
        driver.state["next_beat"] = (_NOW + timedelta(hours=1)).isoformat()
        assert driver.step(_NOW) == "beat"
        assert driver.step(_NOW + timedelta(seconds=30)) is None
        assert len(_prompts(out)) == 1
    finally:
        driver.close()


def test_entity_signal_attribution_alongside_a_queue_signal(tmp_path):
    """When the queue scan already found a reason the beat keeps it; the event
    still attributes the entity whose signal the driver consumed."""
    fake, out = _write_fake(tmp_path), tmp_path / "req.jsonl"
    driver = _driver(tmp_path, _seams(fake, out))
    entity = "triage-tower-a1b2c3"
    _session(driver.settings.state_dir, entity, functional_role="review")
    el.claim_entity_signal(driver.settings.state_dir, entity, driver.settings.name)
    try:
        assert driver.step(_NOW) == "beat"
        beat = [e for e in _events(driver.settings) if e["kind"] == "beat"][-1]
        assert beat["signaled_by"] == entity
        assert beat["functional_role"] == "review"
    finally:
        driver.close()


def test_overseer_cli_claim_release_and_handoff(tmp_path):
    """`agentflow overseer claim|release|handoff` reach the lease store - the
    same subparsers overseer.py registers."""
    from agentflow_loop.cli_commands import overseer as ov_cmd
    from agentflow_loop.cli_commands import overseer_entities as ov_cli
    ap = argparse.ArgumentParser(prog="agentflow")
    sub = ap.add_subparsers(dest="cmd", required=True)
    ov_cmd.add_parser(sub)
    settings = SimpleNamespace(state_dir=tmp_path / "state")

    args = ap.parse_args(["overseer", "claim", "row", "AgentFlow/Foo.md",
                          "--entity", "triage-tower-a1"])
    assert ov_cli.dispatch(args, settings) == 0
    held = leases.load(settings.state_dir)
    assert held["entity-row:AgentFlow/Foo.md"]["holder"] == "triage-tower-a1"

    # a refused claim exits 1; a coalesced signal is the spec's no-op message
    args = ap.parse_args(["overseer", "claim", "row", "AgentFlow/Foo.md",
                          "--entity", "review-tower-b2"])
    assert ov_cli.dispatch(args, settings) == 1
    args = ap.parse_args(["overseer", "claim", "signal", "tower-b",
                          "--entity", "triage-tower-a1"])
    assert ov_cli.dispatch(args, settings) == 0
    args = ap.parse_args(["overseer", "claim", "signal", "tower-b",
                          "--entity", "review-tower-b2"])
    assert ov_cli.dispatch(args, settings) == 0                    # coalesced

    # release honors the holder rule; handoff moves row/child to a live entity
    args = ap.parse_args(["overseer", "release", "row", "AgentFlow/Foo.md",
                          "--entity", "review-tower-b2"])
    assert ov_cli.dispatch(args, settings) == 1                    # not the holder
    args = ap.parse_args(["overseer", "release", "row", "AgentFlow/Foo.md",
                          "--entity", "triage-tower-a1"])
    assert ov_cli.dispatch(args, settings) == 0
    args = ap.parse_args(["overseer", "claim", "child", "AgentFlow/Bar.md",
                          "--entity", "triage-tower-a1"])
    assert ov_cli.dispatch(args, settings) == 0
    _session(settings.state_dir, "review-tower-b2")
    args = ap.parse_args(["overseer", "handoff", "triage-tower-a1",
                          "review-tower-b2"])
    assert ov_cli.dispatch(args, settings) == 0
    held = leases.load(settings.state_dir)
    assert held["entity-child:AgentFlow/Bar.md"]["holder"] == "review-tower-b2"
    assert held["entity-signal:tower-b"]["holder"] == "triage-tower-a1"
