"""Multi-instance IDE overseer A: per-entity state namespacing under
<state_dir>/entities/<entity>/ and the one-time legacy scratch migration
ledger (spec docs/superpowers/specs/2026-10-07-multi-instance-ide-overseer-
design.md §5)."""

import hashlib
import json

import pytest

from agentflow_loop import overseer_entities as oe


def _session(entity="triage-laptop-a1b2c3", **overrides):
    session = {"entity": entity, "functional_role": "triage",
               "auth_role": "worker", "actor": "devin-laptop",
               "install": "personal-laptop", "agent_id": "01JABCDEF",
               "cursor_name": "devin-laptop-JABCDEF",
               "hello_at": "2026-10-07T22:00:00+00:00",
               "lease_expires_at": "2026-10-07T22:05:00+00:00"}
    session.update(overrides)
    return session


def test_entity_state_dir_namespaces_per_entity(tmp_path):
    state = tmp_path / "state"
    assert oe.entity_state_dir(state, "triage-laptop-a1b2c3") == \
        state / "entities" / "triage-laptop-a1b2c3"
    assert oe.entity_state_dir(state, "triage-laptop-b2c3d4") != \
        oe.entity_state_dir(state, "triage-laptop-a1b2c3")


def test_entity_state_dir_refuses_a_non_slug_entity(tmp_path):
    """entities/<entity>/ must never be a path escape - only the registry's
    slug shape is allowed through."""
    for bad in ("", "..", "../state", "a/b", "UPPER", "with space", "-lead"):
        with pytest.raises(ValueError, match="slug"):
            oe.entity_state_dir(tmp_path, bad)


def test_session_path_and_write_session_lay_out_session_json(tmp_path):
    """<state_dir>/entities/<entity>/session.json carries the full session
    metadata shape the spec names."""
    state = tmp_path / "state"
    session = _session()

    path = oe.write_session(state, session)

    assert path == oe.entity_session_path(state, "triage-laptop-a1b2c3")
    assert path == state / "entities" / "triage-laptop-a1b2c3" / "session.json"
    assert json.loads(path.read_text(encoding="utf-8")) == session
    assert set(session) == set(oe.SESSION_FIELDS)


def test_write_session_requires_the_full_schema(tmp_path):
    """A session missing any field would mis-attribute audit lines - the write
    refuses rather than record a partial identity."""
    with pytest.raises(ValueError, match="missing"):
        oe.write_session(tmp_path, {"entity": "triage-laptop-a1b2c3"})
    with pytest.raises(ValueError):
        oe.write_session(tmp_path, "not-a-dict")


def test_resident_driver_entity_uses_the_install_suffix(tmp_path):
    """<install>-resident-driver renders install through the same suffix table
    every other install-scoped name uses; an unmapped install keeps its name."""
    assert oe.resident_driver_entity("personal-laptop") == "laptop-resident-driver"
    assert oe.resident_driver_entity("tower-b") == "tower-resident-driver"
    assert oe.resident_driver_entity("satellite") == "satellite-resident-driver"


def _legacy(scratch):
    (scratch / "overseer-state.txt").write_text("cursor=17\n", encoding="utf-8")
    (scratch / "overseer-cycles.jsonl").write_text('{"cycle": 1}\n',
                                                 encoding="utf-8")


def test_copy_legacy_scratch_copies_under_state_dir_with_a_ledger(tmp_path):
    """The checkout's .devin-scratch files are copied - never moved - into the
    resident driver's entity scratch, with a migration.json ledger recording
    source paths, sha256 checksums and copied_at."""
    scratch = tmp_path / "checkout" / ".devin-scratch"
    scratch.mkdir(parents=True)
    _legacy(scratch)
    state = tmp_path / "state"

    ledger = oe.copy_legacy_scratch(scratch, state, "personal-laptop")

    entity_dir = state / "entities" / "laptop-resident-driver"
    assert (entity_dir / "scratch" / "overseer-state.txt").read_text(
        encoding="utf-8") == "cursor=17\n"
    assert (entity_dir / "scratch" / "overseer-cycles.jsonl").read_text(
        encoding="utf-8") == '{"cycle": 1}\n'

    on_disk = json.loads((entity_dir / "migration.json").read_text(encoding="utf-8"))
    assert on_disk == ledger
    assert ledger["entity"] == "laptop-resident-driver"
    assert ledger["install"] == "personal-laptop"
    assert ledger["copied_at"]
    assert len(ledger["files"]) == 2
    row = next(f for f in ledger["files"]
               if f["source"].endswith("overseer-state.txt"))
    source_bytes = (scratch / "overseer-state.txt").read_bytes()
    assert row["sha256"] == hashlib.sha256(source_bytes).hexdigest()
    assert row["bytes"] == len(source_bytes)
    assert row["dest"].endswith("overseer-state.txt")

    # The originals were copied, never moved or mutated.
    assert (scratch / "overseer-state.txt").read_text(
        encoding="utf-8") == "cursor=17\n"
    assert (scratch / "overseer-cycles.jsonl").read_text(
        encoding="utf-8") == '{"cycle": 1}\n'


def test_copy_legacy_scratch_runs_once(tmp_path):
    """The ledger is the record that the migration happened: a second call
    returns it unchanged and does not re-copy, so a source file that changed
    later can never silently overwrite the migrated copy."""
    scratch = tmp_path / ".devin-scratch"
    scratch.mkdir(parents=True)
    _legacy(scratch)
    state = tmp_path / "state"
    first = oe.copy_legacy_scratch(scratch, state, "personal-laptop")

    (scratch / "overseer-state.txt").write_text("cursor=99\n", encoding="utf-8")
    second = oe.copy_legacy_scratch(scratch, state, "personal-laptop")

    assert second == first
    assert (state / "entities" / "laptop-resident-driver" / "scratch"
            / "overseer-state.txt").read_text(encoding="utf-8") == "cursor=17\n"


def test_copy_legacy_scratch_tolerates_missing_sources(tmp_path):
    """A checkout missing one (or both) legacy files still migrates what it
    has - the ledger lists only what was actually copied."""
    scratch = tmp_path / ".devin-scratch"
    scratch.mkdir(parents=True)
    (scratch / "overseer-state.txt").write_text("cursor=3\n", encoding="utf-8")

    ledger = oe.copy_legacy_scratch(scratch, tmp_path / "state", "tower-b")

    assert ledger["entity"] == "tower-resident-driver"
    assert [f["source"].rsplit("\\", 1)[-1].rsplit("/", 1)[-1]
            for f in ledger["files"]] == ["overseer-state.txt"]
    empty = oe.copy_legacy_scratch(tmp_path / "no-scratch", tmp_path / "s2",
                                   "tower-b")
    assert empty["files"] == []
    assert (tmp_path / "s2" / "entities" / "tower-resident-driver"
            / "migration.json").exists()
