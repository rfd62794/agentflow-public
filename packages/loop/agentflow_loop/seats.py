"""Overseer seats, phase 1: the name grammar and who-am-I resolution.

A seat is one overseer slot: `<install>.<agent-kind>.<role>[.<n>]`
(docs/superpowers/specs/2026-12-13-overseer-seats-framework.md section 3.1), e.g.
`claude-cloud.claude.lead` or `claude-cloud.claude.builder-agentflow.2`.

A name with no dot is an INSTALL and behaves exactly as it does today: it is the root seat
of that install (same keys, actors and mail), so nothing existing is renamed or migrated.

Pure functions plus a small local record (`<state_dir>/seats/<seat>/seat.json`); no network,
no crypto. The cross-host role lease lives in `seat_leases`.
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

ENV_SEAT = "AGENTFLOW_SEAT"
ENV_ENTITY = "AGENTFLOW_ENTITY"
SEATS_DIR = "seats"

#: One segment of a name (install, kind or role): lowercase ASCII letters, digits and `-`,
#: 1-40 chars, the same rule as `directive_queue_mcp.identity._NAME_RE` for install names
#: (spec 3.1). Never a dot (the separator), `_`, `:` or upper case: `builder-agentflow` is one
#: role segment. seat_leases uses it for role keys too, so lease file names stay injective.
_SEGMENT = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")  # always fullmatch: "$" would accept a trailing newline

#: session_identity client -> agent-kind slug, for mapping an entity to a seat.
_CLIENT_KIND = {"claude-code": "claude", "claude-desktop": "claude", "devin": "devin",
                "agy": "agy"}


class SeatError(ValueError):
    """A malformed or unresolvable seat name."""


@dataclass(frozen=True)
class Seat:
    install: str
    kind: str = ""
    role: str = ""
    n: int = 0                  # 0 = no slot number

    @property
    def root(self) -> bool:
        """A dot-free name: the install itself, the root seat."""
        return not self.kind

    @property
    def name(self) -> str:
        if self.root:
            return self.install
        base = f"{self.install}.{self.kind}.{self.role}"
        return f"{base}.{self.n}" if self.n else base

    def as_dict(self) -> dict:
        return {"seat": self.name, "install": self.install, "kind": self.kind,
                "role": self.role, "n": self.n, "root": self.root}


def _check_segment(value: str, what: str) -> str:
    value = str(value or "")
    if not _SEGMENT.fullmatch(value):
        raise SeatError(f"{what} {value!r} must be lowercase letters, digits or '-' "
                        "(1-40 chars, starting with a letter or digit, no dots)")
    return value


def format_seat(install: str, kind: str = "", role: str = "", n: int = 0) -> Seat:
    """A validated Seat. kind and role come together (or both absent: the root seat)."""
    _check_segment(install, "install")
    if not kind and not role:
        if n:
            raise SeatError("a root seat (install only) has no slot number")
        return Seat(install)
    _check_segment(kind, "agent-kind")
    _check_segment(role, "role")
    n = int(n or 0)
    if n < 0:
        raise SeatError("slot number must be positive")
    return Seat(install, kind, role, n)


def parse_seat(name: str) -> Seat:
    """`<install>` | `<install>.<kind>.<role>` | `<install>.<kind>.<role>.<n>`.

    A fourth segment must be a positive ASCII decimal integer with no leading zero (at most
    9 digits; `str.isdigit` alone would let fullwidth digits through); two segments or more
    than four are not seats. The name is taken as given: surrounding whitespace or a
    trailing newline is refused, never silently trimmed. Raises SeatError with the reason."""
    name = str(name or "")
    if not name:
        raise SeatError("empty seat name")
    parts = name.split(".")
    if len(parts) == 1:
        return format_seat(parts[0])
    if len(parts) == 3:
        return format_seat(*parts)
    if len(parts) == 4:
        slot = parts[3]
        if not (slot.isascii() and slot.isdigit() and slot[:1] != "0" and len(slot) <= 9):
            raise SeatError(f"seat {name!r}: the 4th segment is the slot number "
                            "and must be a positive integer")
        return format_seat(parts[0], parts[1], parts[2], int(slot))
    raise SeatError(f"seat {name!r} is not <install>.<agent-kind>.<role>[.<n>] "
                    "(a dot-free name is an install)")


def is_valid(name: str) -> bool:
    try:
        parse_seat(name)
        return True
    except SeatError:
        return False


def install_of(name: str) -> str:
    """The install a seat (or install) name belongs to; its own name when dot-free."""
    return parse_seat(name).install


def role_key(seat: Seat) -> str:
    """The lease key for a seat's role: `lead`, `builder:<repo>` (spec 3.3). A seat role
    `builder-<repo>` maps to `builder:<repo>` when `<repo>` is itself a valid segment;
    any other role (`builder--x`, `builder-`, `lead`) is its own key.

    Every valid seat role thus maps to a valid lease key (`seat_leases.check_role`), and the
    map is injective: a `<prefix>:<rest>` key comes only from `<prefix>-<rest>`, and a
    role kept as-is has no `:`."""
    role = seat.role
    for prefix in ("builder",):
        rest = role[len(prefix) + 1:]
        if role.startswith(prefix + "-") and _SEGMENT.fullmatch(rest):
            return f"{prefix}:{rest}"
    return role


# ---- the local seat record --------------------------------------------------------------

def seat_dir(state_dir, seat: str) -> Path:
    parse_seat(seat)                                  # a validated name is a safe path part
    return Path(state_dir) / SEATS_DIR / seat


def seat_record_path(state_dir, seat: str) -> Path:
    return seat_dir(state_dir, seat) / "seat.json"


def read_records(state_dir) -> dict[str, dict]:
    """{seat: record} for every seats/<seat>/seat.json; corrupt files are skipped."""
    out: dict[str, dict] = {}
    base = Path(state_dir) / SEATS_DIR
    if not base.is_dir():
        return out
    for child in sorted(base.iterdir()):
        try:
            rec = json.loads((child / "seat.json").read_text(encoding="utf-8"))
            if isinstance(rec, dict) and is_valid(child.name):
                out[child.name] = rec
        except (OSError, ValueError):
            continue
    return out


def write_record(state_dir, seat: Seat, **extra) -> Path:
    path = seat_record_path(state_dir, seat.name)
    path.parent.mkdir(parents=True, exist_ok=True)
    rec = {**seat.as_dict(), "joined_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
           **extra}
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(rec, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def next_free_n(state_dir, install: str, kind: str, role: str) -> int:
    """The lowest slot number >= 1 not taken by a local seat record for this role. Local
    only: another host can pick the same n, which the role lease then catches."""
    taken = {s.n for name in read_records(state_dir)
             for s in [parse_seat(name)]
             if (s.install, s.kind, s.role) == (install, kind, role)}
    n = 1
    while n in taken:
        n += 1
    return n


# ---- who am I ---------------------------------------------------------------------------

def entity_seat(session: dict, client: str = "") -> Seat:
    """Map an `overseer join` entity record onto its sub-seat: `<install>.<kind>.<role>`
    (the entity label stays the audit name). The kind comes from the session client
    (claude-code -> claude); unknown clients map to `agent`."""
    install = str(session.get("install") or "")
    role = re.sub(r"[^a-z0-9-]", "-", str(session.get("functional_role") or "").lower()) \
        .strip("-")[:40] or "entity"
    return format_seat(install, _CLIENT_KIND.get(client, "agent"), role)


def resolve(state_dir, install: str, *, explicit: str = "", env: dict | None = None,
            client: str = "") -> tuple[Seat, str]:
    """(seat, source) for this process. Order: `explicit` (--seat), AGENTFLOW_SEAT,
    AGENTFLOW_ENTITY (mapped to its sub-seat), the only seat.json under the state dir,
    else the install's root seat. The root seat means an existing install: no migration."""
    env = os.environ if env is None else env
    if str(explicit or "").strip():
        return parse_seat(explicit), "--seat"
    if str(env.get(ENV_SEAT) or "").strip():
        return parse_seat(env[ENV_SEAT]), ENV_SEAT
    entity = str(env.get(ENV_ENTITY) or "").strip()
    if entity:
        try:
            from agentflow_loop import overseer_entities as oe
            return entity_seat(oe.read_session(state_dir, entity), client), ENV_ENTITY
        except Exception:                                        # noqa: BLE001
            pass                     # an unreadable entity falls through to the next source
    known = read_records(state_dir)
    if len(known) == 1:
        return parse_seat(next(iter(known))), "seat.json"
    return format_seat(install), "install"
