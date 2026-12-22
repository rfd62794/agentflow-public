"""Seats phase 1: the name grammar and resolution order (no network, no crypto)."""

import itertools
import json

import pytest

from agentflow_loop import seats


@pytest.mark.parametrize("name,parts", [
    ("personal-laptop", ("personal-laptop", "", "", 0)),
    ("claude-cloud", ("claude-cloud", "", "", 0)),
    ("claude-cloud.claude.lead", ("claude-cloud", "claude", "lead", 0)),
    ("towera.devin.builder-agentflow", ("towera", "devin", "builder-agentflow", 0)),
    ("claude-cloud.claude.builder-agentflow.2", ("claude-cloud", "claude", "builder-agentflow", 2)),
])
def test_parse_and_format_round_trip(name, parts):
    seat = seats.parse_seat(name)
    assert (seat.install, seat.kind, seat.role, seat.n) == parts
    assert seat.name == name
    assert seats.format_seat(*parts).name == name


@pytest.mark.parametrize("bad", ["", "a.b", "a.b.c.d.e", "a.b.c.x", "a.b.c.0", "a..c", ".b.c",
                                 "a.b.c d", "a b", "a.b.", "a.b.c.-1", "-a", "a.b/c.d",
                                 # spec 3.1: each part is lowercase [a-z0-9-], like _NAME_RE
                                 "Inst", "a.Claude.lead", "a.b.builder-AgentFlow", "a.b.c_d",
                                 "a.b.builder:x", "a" * 41, "a.b." + "c" * 41,
                                 # slot: positive ASCII decimal, no leading zero, <= 9 digits
                                 "a.b.c.02", "a.b.c.+2", "a.b.c. 2", "a.b.c.1234567890",
                                 "a.b.c.\u00b2",
                                 # a "$"-anchored part regex let a newline end a part
                                 "a.b\n.c", "a\n.b.c", "a.b.c\n.2",
                                 # the whole name is taken as given, never trimmed
                                 " a.b.c", "a.b.c\n", "a.b.c\t", "a.b.c.1\n", "\x1fa.b.c",
                                 "a.b.c\x0b", "\xa0a.b.c", " install\n"])
def test_malformed_names_are_refused(bad):
    assert not seats.is_valid(bad)
    with pytest.raises(seats.SeatError):
        seats.parse_seat(bad)


@pytest.mark.parametrize("slot", ["\uff12", "\uff11\uff12", "\u0662", "\u0968"])
def test_non_ascii_digit_slot_numbers_are_refused(slot):
    """str.isdigit() is True for fullwidth / Arabic-Indic / Devanagari digits and int()
    accepts them, so `a.b.c.\uff12` used to parse as slot 2 under a name that does not
    round-trip. Only ASCII digits are a slot number."""
    assert slot.isdigit()
    name = f"claude-cloud.claude.lead.{slot}"
    assert not seats.is_valid(name)
    with pytest.raises(seats.SeatError, match="slot number"):
        seats.parse_seat(name)


def test_entity_role_maps_into_the_lowercase_charset():
    seat = seats.entity_seat({"install": "personal-laptop", "functional_role": "Triage_Lead"},
                             "devin")
    assert seat.name == "personal-laptop.devin.triage-lead"


def test_dot_free_name_is_an_existing_install_with_no_migration():
    """Every install name in docs/identity maps to itself as a root seat."""
    from agentflow_loop.config import REPO_ROOT
    names = sorted(p.name[:-len(".pub")] for p in (REPO_ROOT / "docs" / "identity").glob("*.pub")
                   if not p.name.endswith(".sign"))
    assert names, "expected published installs in docs/identity"
    for name in names:
        seat = seats.parse_seat(name)
        assert seat.root and seat.name == name and seats.install_of(name) == name


def test_dotted_seat_install_is_its_parent():
    assert seats.install_of("claude-cloud.claude.lead.2") == "claude-cloud"


def test_role_key_maps_builder_roles():
    assert seats.role_key(seats.parse_seat("x.claude.lead")) == "lead"
    assert seats.role_key(seats.parse_seat("x.claude.builder-agentflow.3")) == "builder:agentflow"
    assert seats.role_key(seats.parse_seat("x.claude.reviewer")) == "reviewer"


@pytest.mark.parametrize("role, key", [
    ("builder--x", "builder--x"),        # `builder:-x` would be an invalid lease key
    ("builder---", "builder---"),
    ("builder-", "builder-"),
    ("builder", "builder"),
    ("builder-a", "builder:a"),
    ("builder-a-", "builder:a-"),
    ("builderx", "builderx"),
    ("builder-" + "a" * 32, "builder:" + "a" * 32),
])
def test_role_key_is_always_a_valid_lease_key(role, key):
    from agentflow_loop import seat_leases
    got = seats.role_key(seats.format_seat("x", "claude", role))
    assert got == key and seat_leases.check_role(got) == got


def test_role_key_is_injective_and_valid_over_builder_like_roles():
    """Every valid seat role over a small alphabet near the `builder-` prefix: the key is
    accepted by seat_leases.check_role and no two roles share a key (or a lease file)."""
    from agentflow_loop import seat_leases
    roles = {"builder"}
    for n in range(1, 4):
        for tail in itertools.product("a-", repeat=n):
            roles.add("builder" + "".join(tail))
            roles.add("builder-" + "".join(tail))
    roles = {r for r in roles if seats._SEGMENT.fullmatch(r)}
    keys = {}
    for role in roles:
        key = seats.role_key(seats.format_seat("x", "claude", role))
        assert seat_leases.check_role(key) == key, role
        assert key not in keys, (role, keys.get(key))
        keys[key] = role
    assert len({seat_leases.lease_path(k) for k in keys}) == len(roles)


def test_next_free_n_skips_local_records(tmp_path):
    s1 = seats.format_seat("inst", "claude", "builder-r", 1)
    seats.write_record(tmp_path, s1)
    assert seats.next_free_n(tmp_path, "inst", "claude", "builder-r") == 2
    assert seats.next_free_n(tmp_path, "inst", "claude", "lead") == 1


def test_resolution_order(tmp_path):
    inst = "claude-cloud"
    # nothing set: the install's root seat
    assert seats.resolve(tmp_path, inst, env={}) == (seats.parse_seat(inst), "install")
    # the only local record
    seats.write_record(tmp_path, seats.format_seat(inst, "claude", "lead"))
    assert seats.resolve(tmp_path, inst, env={})[1] == "seat.json"
    # two records are ambiguous: back to the root seat
    seats.write_record(tmp_path, seats.format_seat(inst, "claude", "reviewer"))
    assert seats.resolve(tmp_path, inst, env={})[1] == "install"
    # entity beats the record, AGENTFLOW_SEAT beats the entity, --seat beats all
    ent = tmp_path / "entities" / "triage-laptop-a7f3k1"
    ent.mkdir(parents=True)
    (ent / "session.json").write_text(json.dumps(
        {"entity": "triage-laptop-a7f3k1", "functional_role": "triage",
         "install": "personal-laptop"}), encoding="utf-8")
    seat, src = seats.resolve(tmp_path, inst, client="devin",
                              env={"AGENTFLOW_ENTITY": "triage-laptop-a7f3k1"})
    assert (seat.name, src) == ("personal-laptop.devin.triage", "AGENTFLOW_ENTITY")
    env = {"AGENTFLOW_ENTITY": "triage-laptop-a7f3k1", "AGENTFLOW_SEAT": "a.claude.lead"}
    assert seats.resolve(tmp_path, inst, env=env) == (seats.parse_seat("a.claude.lead"),
                                                       "AGENTFLOW_SEAT")
    assert seats.resolve(tmp_path, inst, explicit="b.agy.lead", env=env)[1] == "--seat"


def test_unreadable_entity_falls_through(tmp_path):
    seat, src = seats.resolve(tmp_path, "inst", env={"AGENTFLOW_ENTITY": "ghost"})
    assert (seat.name, src) == ("inst", "install")


def test_bad_env_seat_raises(tmp_path):
    with pytest.raises(seats.SeatError):
        seats.resolve(tmp_path, "inst", env={"AGENTFLOW_SEAT": "a.b"})
