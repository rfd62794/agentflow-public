"""Per-instance session metadata for multi-instance IDE/CLI overseer entities.

spec docs/superpowers/specs/2026-10-07-multi-instance-ide-overseer-design.md
§5: every enrolled overseer entity gets `<state_dir>/entities/<entity>/` for
the state that used to be a singleton `.devin-scratch` shared by every
instance - session metadata (`session.json`) and per-instance scratch. The
token/entity registry itself stays in directive_queue_mcp/entity_tokens.py;
this module knows nothing about tokens - it only owns paths under state_dir,
and state lives outside the checkout by the same rule everything else here
follows.

The legacy checkout scratch (`<checkout>/.devin-scratch/overseer-state.txt`,
`overseer-cycles.jsonl`) belongs to the resident driver, whose conventional
entity namespace is `<install>-resident-driver`; copy_legacy_scratch COPIES
it there once - never moves, never mutates the checkout - and writes a
migration.json ledger (source paths, sha256 checksums, copied_at) beside it.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path

from directive_queue_mcp import queue_block as qb

_ENTITY_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")

#: The scratch filenames the singleton-overseer era left in the checkout.
LEGACY_SCRATCH_FILES = ("overseer-state.txt", "overseer-cycles.jsonl")

#: session.json's shape: who the instance is, under which authority, and the
#: mailbox-cursor / presence-lease identifiers its hello stamped.
SESSION_FIELDS = ("entity", "functional_role", "auth_role", "actor", "install",
                  "agent_id", "cursor_name", "hello_at", "lease_expires_at")


def _entity(entity: str) -> str:
    entity = str(entity or "").strip()
    if not _ENTITY_RE.match(entity):
        raise ValueError(
            f"entity {entity!r} must be a slug - lowercase letters, digits and "
            "dashes (the registry's entity shape); anything else could escape "
            "the entities/ tree")
    return entity


def _install_label(install: str) -> str:
    """<install> inside an entity-scoped name is the install's short suffix
    (personal-laptop -> laptop), the same spelling devin-laptop-overseer and
    the entity auto-generation use; an install outside INSTALL_SUFFIXES keeps
    its configured name verbatim - never invent a suffix."""
    return qb.INSTALL_SUFFIXES.get(str(install or "").strip(),
                                   str(install or "").strip())


def resident_driver_entity(install: str) -> str:
    """The conventional entity namespace the resident overseer driver's legacy
    state migrates under: `<install>-resident-driver`. A state namespace, NOT
    an enrolled entity - the resident driver keeps its devin-overseer actor
    and its own overseer-driver.json untouched."""
    return f"{_install_label(install)}-resident-driver"


def entity_state_dir(state_dir: Path, entity: str) -> Path:
    """`<state_dir>/entities/<entity>/` - the per-instance state root."""
    return Path(state_dir) / "entities" / _entity(entity)


def entity_session_path(state_dir: Path, entity: str) -> Path:
    """`<state_dir>/entities/<entity>/session.json`."""
    return entity_state_dir(state_dir, entity) / "session.json"


def write_session(state_dir: Path, session: dict) -> Path:
    """Write `<entity>/session.json` - the per-instance session metadata
    ({entity, functional_role, auth_role, actor, install, agent_id,
    cursor_name, hello_at, lease_expires_at}). Every named field must be
    present: a session that cannot say who it is or under which authority it
    acts would mis-attribute audit lines. Returns the path."""
    if not isinstance(session, dict):
        raise ValueError("session must be a dict of the SESSION_FIELDS shape")
    missing = [key for key in SESSION_FIELDS if key not in session]
    if missing:
        raise ValueError(f"session is missing {missing}")
    path = entity_session_path(state_dir, session["entity"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(session, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8")
    return path


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _ledger_matches(ledger: dict, scratch_root: Path) -> bool:
    """True when an existing migration.json still describes reality: every
    recorded dest exists with its recorded sha256/bytes, and every legacy
    source file present in the checkout is already in the ledger (a source
    that arrived after the migration still needs its copy)."""
    files = ledger.get("files")
    if not isinstance(files, list):
        return False
    recorded = set()
    for rec in files:
        if not isinstance(rec, dict):
            return False
        dest = Path(str(rec.get("dest") or ""))
        recorded.add(dest.name)
        try:
            if not dest.is_file() or dest.stat().st_size != rec.get("bytes") \
                    or _sha256(dest) != rec.get("sha256"):
                return False
        except OSError:
            return False
    return all(name in recorded for name in LEGACY_SCRATCH_FILES
               if (scratch_root / name).is_file())


def copy_legacy_scratch(checkout_scratch_dir: Path, state_dir: Path,
                        install: str) -> dict:
    """One-time copy of the checkout's legacy overseer scratch into the
    resident-driver entity namespace under state_dir; returns the ledger.

    `checkout_scratch_dir` is the checkout's `.devin-scratch` directory. Each
    of LEGACY_SCRATCH_FILES found there is copied (never renamed, moved or
    mutated) into `entities/<install>-resident-driver/scratch/`, and
    `migration.json` beside it records {entity, install, copied_at, files:
    [{source, dest, sha256, bytes}]} so the migration is auditable. Source
    files absent from the checkout simply do not appear in the ledger.

    Idempotent: an existing migration.json whose recorded checksums still
    match the copied files means the migration already ran - the call returns
    the recorded ledger without re-copying. A ledger whose checksums no longer
    match (a tampered or partial copy) re-copies from the pristine source and
    rewrites the ledger; a malformed ledger is rebuilt the same way.
    """
    scratch_root = Path(checkout_scratch_dir)
    entity = resident_driver_entity(install)
    entity_dir = entity_state_dir(state_dir, entity)
    ledger_path = entity_dir / "migration.json"
    if ledger_path.is_file():
        try:
            old = json.loads(ledger_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            old = None
        if isinstance(old, dict) and _ledger_matches(old, scratch_root):
            return old
    dest_dir = entity_dir / "scratch"
    dest_dir.mkdir(parents=True, exist_ok=True)
    files = []
    for name in LEGACY_SCRATCH_FILES:
        source = scratch_root / name
        if not source.is_file():
            continue
        dest = dest_dir / name
        shutil.copy2(source, dest)
        files.append({"source": str(source), "dest": str(dest),
                      "sha256": _sha256(dest), "bytes": dest.stat().st_size})
    ledger = {"entity": entity, "install": str(install),
              "copied_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "files": files}
    ledger_path.write_text(json.dumps(ledger, indent=2, sort_keys=True) + "\n",
                           encoding="utf-8")
    return ledger


def sessions(state_dir: Path) -> dict[str, dict]:
    """Every session.json under entities/, keyed by entity name. Malformed files are
    skipped - a corrupt session must not blind list/whoami to the healthy ones."""
    base = Path(state_dir) / "entities"
    found: dict[str, dict] = {}
    if not base.is_dir():
        return found
    for child in sorted(base.iterdir()):
        try:
            found[child.name] = read_session(state_dir, child.name)
        except (OverseerEntityError, ValueError):
            continue    # unreadable session, or a name _entity() won't validate
    return found


def entity_events_path(state_dir: Path, entity: str) -> Path:
    return entity_state_dir(state_dir, entity) / "events.jsonl"


def entities_audit_path(state_dir: Path) -> Path:
    return Path(state_dir) / "entities-audit.jsonl"


def project_events(state_dir: Path, *, entity: str = "") -> dict[str, int]:
    """Rebuild per-entity events.jsonl from the authoritative entities-audit.jsonl.

    The middleware's audit log is the single source of truth; each entity's
    events.jsonl is a projection of the audit lines that name it, rewritten
    wholesale so a stale projection can never outlive the log it came from.
    Returns {entity: event_count} for the entities that were (re)projected.
    Lines that cannot be parsed or carry no entity are ignored."""
    audit = entities_audit_path(state_dir)
    rows: dict[str, list[str]] = {}
    if audit.is_file():
        for line in audit.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                name = json.loads(line).get("entity", "")
            except json.JSONDecodeError:
                continue
            if name:
                rows.setdefault(name, []).append(line)
    names = sorted(rows)
    if entity:
        names = [entity]
    else:
        # union in every entity that has local state: a session.json means it
        # joined, an events.jsonl means a projection exists - either can be
        # stale once the audit no longer names it, and a stale projection must
        # truncate rather than outlive its source.
        base = Path(state_dir) / "entities"
        projected = {p.parent.name for p in base.glob("*/events.jsonl")} \
            if base.is_dir() else set()
        names = sorted(set(names) | set(sessions(state_dir)) | projected)
    counts: dict[str, int] = {}
    for name in names:
        try:
            path = entity_events_path(state_dir, name)
        except ValueError:
            continue                 # an audit line can carry an invalid slug
        lines = rows.get(name, [])
        if not lines and not path.is_file():
            continue                     # no rows and nothing stale to truncate
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(l + "\n" for l in lines), encoding="utf-8")
        counts[name] = len(lines)
    return counts


def read_session(state_dir: Path, entity: str) -> dict:
    """session.json for `entity`, or raise OverseerEntityError."""
    path = entity_session_path(state_dir, entity)
    if not path.is_file():
        raise OverseerEntityError(
            f"entity {entity} has no session.json - has it joined "
            "(`agentflow overseer join --role ...`)?")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise OverseerEntityError(f"entity {entity} session.json unreadable: {exc}")


class OverseerEntityError(Exception):
    """A session.json or entity directory is missing or unreadable."""
