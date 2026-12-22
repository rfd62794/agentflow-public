"""Entity bearer tokens for non-stdio MCP clients (Claude Desktop, the Devin IDE).

spec docs/superpowers/specs/2026-09-27-mcp-entities.md §2/D1: one install's stdio
queue MCP spawns one process per client with that client's DQ_ACTOR baked in; a
shared tailnet endpoint serves many callers in ONE process, so identity has to
ride the request. Enrolled bearer tokens do that.

- **Registry**: `<state_dir>/identity/entities.json` - a JSON object keyed by the
  SHA-256 of each token (the raw token is never stored; the hash is a lookup key,
  not a shared-secret compare). Written user-only from the first byte - O_CREAT
  plus an explicit chmod 0o600 after every write, deliberately diverging from
  identity._write_private's O_EXCL (which is right for a one-time key file but
  would make a read-modify-write registry fail on its second enroll).
- **Actor**: the entity name is a label ("devin-ide"), never the ledger actor.
  `enroll` derives the actor the same way config.human_actor() scopes
  robert-claude per install: `<entity>-<install suffix>`. `--install` is honored
  only when the resulting actor lands in queue_block.HUMAN_ACTORS - Robert's own
  tokens are the only ones that may claim a different install; anything else is
  refused outright. An observer always resolves to `<entity>-observer`, a form
  that cannot collide with a HUMAN_ACTORS/DELEGATE_ACTORS/DISPATCH_ACTORS member
  or a real dispatched-agent name, so the existing actor-set gates refuse it on
  every human/delegate edge.
- **Token**: `secrets.token_urlsafe(32)` - the same entropy class as the mailbox
  hub's shared token. Printed once, at enroll/rotate; `list` never shows it.
- **Functional role**: overseer IDE/CLI instances enroll through
  `enroll_overseer` (multi-instance design, docs/superpowers/specs/
  2026-10-07-multi-instance-ide-overseer-design.md §3/§4). It auto-generates a
  `<functional_role>-<install>-<short-id>` entity, resolves the auth role from
  `[overseer] auth.<functional_role>` (an explicit override needs an approver
  caller) and the actor from `[overseer] actor.<functional_role>.<auth_role>`
  (falling back to the same `_actor_for` derivation). Records carry
  `functional_role` so audit lines can say both who typed and under which
  authority. The two role axes are fixed at enrollment; no API lets an entity
  change its own.
- **Fail closed**: resolve() returns None for an unknown, revoked, or malformed
  token and for a missing or malformed registry - never a guess.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import threading
from datetime import datetime, timezone
from pathlib import Path

from directive_queue_mcp import config
from directive_queue_mcp import queue_block as qb

ROLES = ("observer", "worker", "delegate", "approver")
OBSERVER_SUFFIX = "-observer"

_ENTITY_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
_FUNCTIONAL_ROLE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,19}$")
_lock = threading.Lock()
# Cross-process exclusion for the registry's read-modify-write: two CLIs racing
# (an enroll and a rotate) would otherwise drop one row. store.QueueLock's file
# lives under the AgentFlow checkout's git common dir; its own name keeps it
# from contending with queue writes.
_LOCK_ROOT = Path(__file__).resolve().parents[3]
_LOCK_NAME = "agentflow-entities.lock"


def _file_lock():
    from directive_queue_mcp import store
    return store.QueueLock(_LOCK_ROOT, name=_LOCK_NAME)


class EntityTokenError(ValueError):
    pass


def _registry_path(state_dir: Path) -> Path:
    return Path(state_dir) / "identity" / "entities.json"


def _load(state_dir: Path) -> dict:
    """The {token_sha256: record} registry; {} when absent, EntityTokenError when
    it exists but is not a JSON object of records (a corrupt file is fixed by
    hand, never silently reaped - a wiped registry locks every client out)."""
    try:
        text = _registry_path(state_dir).read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise EntityTokenError(f"cannot read {_registry_path(state_dir)}: {exc}") from exc
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise EntityTokenError(f"{_registry_path(state_dir)} is malformed ({exc}); "
                               "fix it by hand - a reaped registry locks every client out") \
            from exc
    if not isinstance(data, dict) or not all(isinstance(rec, dict) for rec in data.values()):
        raise EntityTokenError(f"{_registry_path(state_dir)} is malformed; "
                               "fix it by hand - a reaped registry locks every client out")
    return data


def _save(state_dir: Path, registry: dict) -> None:
    """Write the registry user-only, atomically (tmp file + os.replace so a reader
    mid-write never sees a torn file), chmod 0o600 after every write."""
    path = _registry_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(registry, indent=2, sort_keys=True) + "\n")
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        tmp.unlink(missing_ok=True)
        raise
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _actor_is_properly_reserved(actor: str, role: str) -> bool:
    """False when `actor` is a name only a specific role may hold and this
    record's role is not that one - the single check both enroll() (refuse up
    front) and resolve() (fail closed on anything already in the registry)
    apply, so the two can never drift apart.

    Non-reserved actors (anything outside queue_block.DISPATCH_ACTORS) pass for
    every role - that is the ordinary devin-ide-laptop / devin-ide-observer
    shape this module was built for. A reserved name has exactly one role that
    may legitimately carry it: HUMAN_ACTORS <-> approver (Robert's own stamp),
    DELEGATE_ACTORS <-> delegate (devin-overseer's stamp, granted via
    DQ_ACTOR on installs that opt in - never minted by this module, but an
    existing record in that shape is still honoured). agentflow-tick and any
    other DISPATCH_ACTORS member that is neither carries no role at all: no
    bearer token may ever claim it.
    """
    if actor == qb.CORE_ACTOR:
        return False        # internal call argument only: no role may hold it
    if actor not in qb.DISPATCH_ACTORS:
        return True
    if role == "approver":
        return actor in qb.HUMAN_ACTORS
    if role == "delegate":
        return actor in qb.DELEGATE_ACTORS
    return False


def _actor_for(entity: str, role: str, install: str | None) -> tuple[str, str]:
    """(actor, install label recorded) for an enrollment.

    Observer: always `<entity>-observer` - a suffix no HUMAN/DELEGATE/DISPATCH
    member or dispatched-agent name carries, so the existing gates refuse it on
    every write edge without a new authorization layer. `--install` is refused
    for observers (they never speak for an install).

    Every other role: `<entity>-<install suffix>`, install defaulting to this
    process's own [install].name. An explicit `--install` is honored only when
    the resulting actor lands in HUMAN_ACTORS - the approver path
    (robert-claude-tower et al.) is Robert's, and no other entity may claim it.

    Whatever actor comes out of either branch is then checked against
    _actor_is_properly_reserved: an entity/role pair that happens to derive a
    HUMAN_ACTORS, DELEGATE_ACTORS or DISPATCH_ACTORS name (config.human_actor
    only suffixes - it has no idea `role` even exists, so `robert-claude
    --role worker` on an install whose suffix matches, or any entity on an
    install with no [install].name configured at all, would otherwise derive
    exactly one of Robert's own names or devin-overseer's) is refused with a
    clear error rather than silently minted. This is a validation refusal, not
    a structural rename (unlike the observer's -observer suffix), because a
    worker/delegate token's whole point is to log and rate-limit as the plain
    install-scoped actor (`devin-ide-laptop`) other tooling already expects;
    reshaping that name would just move the surprise from "which authority
    does this token have" to "which actor does this token log as."
    """
    if role == "observer":
        if install is not None:
            raise EntityTokenError(
                "--install is meaningless for an observer: its actor is always "
                f"{entity}-observer and never lands in an authority set")
        actor, install_label = f"{entity}{OBSERVER_SUFFIX}", ""
    elif install is None:
        name = config.install_name()
        actor, install_label = config.human_actor(entity), name
    else:
        scoped = f"{entity}-{qb.INSTALL_SUFFIXES.get(install, install)}"
        if scoped not in qb.HUMAN_ACTORS:
            raise EntityTokenError(
                f"--install is only honored when the actor it derives is one of Robert's "
                f"own ({sorted(qb.HUMAN_ACTORS)}); {scoped!r} is not")
        actor, install_label = scoped, install
    if not _actor_is_properly_reserved(actor, role):
        raise EntityTokenError(
            f"{entity!r} enrolled with role {role!r} derives the actor {actor!r}, "
            "which is reserved: only role='approver' (with an explicit --install "
            "landing in HUMAN_ACTORS) or role='delegate' (landing in "
            "DELEGATE_ACTORS) may ever hold a reserved actor, and no role may "
            "hold a dispatch-only name like agentflow-tick or agentflow-core - pick a different "
            "entity name")
    return actor, install_label


def enroll(state_dir: Path, entity: str, role: str, *, install: str | None = None,
           actor: str | None = None, functional_role: str = "") -> str:
    """Mint a bearer token for `entity` with `role`. Returns the token - the one
    and only place it is ever shown. Refuses a bad entity/role, a second enroll
    for the same entity (rotate is the move for that), and an --install claim no
    actor may speak for. `actor` is left None so _actor_for derives it;
    enroll_overseer passes an explicit one it resolved from the install's
    [overseer] actor map - either way the record lands here and runs the same
    reserved-actor check."""
    entity = str(entity or "").strip()
    if not _ENTITY_RE.match(entity):
        raise EntityTokenError(
            f"entity {entity!r} must be lowercase letters, digits and dashes "
            "(an agent-name shape like devin-ide)")
    if role not in ROLES:
        raise EntityTokenError(f"role must be one of {ROLES} (got {role!r})")
    if actor is None:
        actor, install_label = _actor_for(entity, role, install)
    else:
        actor = str(actor).strip()
        if not actor:
            raise EntityTokenError("an explicit actor must be a non-empty string")
        install_label = str(install) if install else config.install_name()
        if not _actor_is_properly_reserved(actor, role):
            raise EntityTokenError(
                f"{entity!r} enrolled with role {role!r} was given the actor "
                f"{actor!r}, which is reserved: only role='approver' may hold a "
                "HUMAN_ACTORS name and only role='delegate' a DELEGATE_ACTORS "
                "name - fix the [overseer] actor map, don't mint around it")
    with _lock, _file_lock():
        registry = _load(state_dir)
        if any(rec.get("entity") == entity for rec in registry.values()):
            raise EntityTokenError(f"{entity} is already enrolled; rotate it instead")
        token = secrets.token_urlsafe(32)
        registry[_hash(token)] = {"entity": entity, "actor": actor,
                                  "install": install_label, "role": role,
                                  "functional_role": str(functional_role or ""),
                                  "created_at": _now()}
        _save(state_dir, registry)
    return token


def revoke(state_dir: Path, entity: str) -> bool:
    """Drop `entity`'s row; the next request with its token fails closed. False
    when the entity was never enrolled."""
    with _lock, _file_lock():
        registry = _load(state_dir)
        dead = [key for key, rec in registry.items() if rec.get("entity") == entity]
        if not dead:
            return False
        for key in dead:
            del registry[key]
        _save(state_dir, registry)
    return True


def rotate(state_dir: Path, entity: str) -> str:
    """Revoke + enroll in one step: the old token is dead the moment this returns,
    and the new record carries the same actor/install/role."""
    with _lock, _file_lock():
        registry = _load(state_dir)
        dead = [key for key, rec in registry.items() if rec.get("entity") == entity]
        if not dead:
            raise EntityTokenError(f"{entity} is not enrolled; enroll it first")
        old = registry[dead[0]]
        for key in dead:
            del registry[key]
        token = secrets.token_urlsafe(32)
        registry[_hash(token)] = {"entity": entity, "actor": old["actor"],
                                  "install": old.get("install", ""), "role": old["role"],
                                  "functional_role": old.get("functional_role", ""),
                                  "created_at": _now()}
        _save(state_dir, registry)
    return token


def list_entities(state_dir: Path) -> list[dict]:
    """entity/role/install/created_at per enrolled token, sorted by entity -
    never the token and never its hash."""
    registry = _load(state_dir)
    out = [{"entity": rec.get("entity"), "role": rec.get("role"),
            "install": rec.get("install", ""), "created_at": rec.get("created_at")}
           for rec in registry.values()]
    return sorted(out, key=lambda rec: str(rec["entity"]))


def _audit_denied(state_dir: Path, rec: dict, reason: str) -> None:
    """One line to <state_dir>/entities-audit.jsonl - the same file
    entity_auth's write-audit uses - for a resolve() that failed closed on a
    reserved-actor/role mismatch. Never the token; best-effort (an OSError here
    must not turn a security refusal into a crash some caller could swallow)."""
    path = Path(state_dir) / "entities-audit.jsonl"
    line = json.dumps({
        "ts": _now(), "entity": rec.get("entity", ""), "actor": rec.get("actor", ""),
        "role": rec.get("role", ""),
        "functional_role": rec.get("functional_role", ""),
        "tool": "resolve", "denied": reason,
    }, sort_keys=True)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass


def resolve(state_dir: Path, token: str) -> dict | None:
    """{entity, actor, install, role, created_at} for an enrolled token; None for
    an unknown, revoked, or malformed token or an unreadable/malformed registry.
    Fails closed - never resolves to a guess.

    Defence in depth for a registry record enroll() itself would now refuse to
    create (a pre-fix leftover, or a hand edit): a reserved actor whose role
    isn't the one edge allowed to hold it (_actor_is_properly_reserved) resolves
    to None too, with an audit line recording the denial - a stale or tampered
    record must never silently carry authority forward.
    """
    if not isinstance(token, str) or not token.strip():
        return None
    try:
        rec = _load(state_dir).get(_hash(token))
    except (EntityTokenError, OSError):
        return None
    if rec is None:
        return None
    if not _actor_is_properly_reserved(str(rec.get("actor", "")), str(rec.get("role", ""))):
        _audit_denied(state_dir, rec, "reserved-actor-role-mismatch")
        return None
    return dict(rec)


def _overseer_config(env: dict | None = None) -> dict:
    """The install's [overseer] table from AGENTFLOW_CONFIG; {} when absent,
    unreadable or not a table - the same read pattern as install_name()."""
    import tomllib
    env = os.environ if env is None else env
    cfg = config._config_path(env)
    if cfg:
        try:
            with open(cfg, "rb") as handle:
                overseer = tomllib.load(handle).get("overseer", {})
            if isinstance(overseer, dict):
                return overseer
        except (OSError, tomllib.TOMLDecodeError):
            pass
    return {}


def _overseer_auth_default(overseer: dict, functional_role: str) -> str:
    """[overseer] auth.<functional_role>; "observer" when the install never
    configured one - fail closed to read-only. A configured value outside
    ROLES is a config mistake to surface, not to silently demote."""
    auth = overseer.get("auth")
    if isinstance(auth, dict) and functional_role in auth:
        value = auth[functional_role]
        if value not in ROLES:
            raise EntityTokenError(
                f"[overseer] auth.{functional_role} = {value!r}; must be one of {ROLES}")
        return value
    return "observer"


def _overseer_actor_map(overseer: dict, functional_role: str,
                        auth_role: str) -> str | None:
    """[overseer] actor.<functional_role>.<auth_role> - the install's stable
    queue actor for this (job, authority) pair; None when unmapped so the
    caller falls back to the _actor_for derivation."""
    actors = overseer.get("actor")
    if not isinstance(actors, dict):
        return None
    per_role = actors.get(functional_role)
    if not isinstance(per_role, dict):
        return None
    actor = per_role.get(auth_role)
    if isinstance(actor, str) and actor.strip():
        return actor.strip()
    return None


def _caller_actor() -> str:
    """The actor asking for an auth_role override: a bearer claim when the
    call came in over the HTTP endpoint (the enrolled token's own actor), else
    the CLI convention service.cli_actor() - DQ_ACTOR/AGENTFLOW_AGENT, Robert
    at a keyboard when neither is set."""
    from directive_queue_mcp import service
    actor = service.bearer_claims().get("actor")
    if actor:
        return service._scoped_actor(str(actor), bool(os.getenv(service.DISPATCHED_ENV)))
    return service.cli_actor()


def enroll_overseer(state_dir: Path, functional_role: str, install: str,
                    auth_role: str | None = None) -> tuple[str, str]:
    """Enroll one IDE/CLI overseer instance; returns (token, entity).

    spec docs/superpowers/specs/2026-10-07-multi-instance-ide-overseer-design.md
    §3/§4: functional_role is the job the instance does (triage, review,
    project or another safe slug); auth_role is the authority the token
    carries - the two are orthogonal and never self-assigned.

    - `entity` is auto-generated as `<functional_role>-<install>-<short-id>`;
      the caller never picks it, so two instances of the same role on one
      install can never collide on the registry's one-row-per-entity rule.
      <install> renders through queue_block.INSTALL_SUFFIXES, so
      personal-laptop reads `laptop` like every other install-scoped name.
    - `auth_role` defaults from [overseer] auth.<functional_role>, failing
      closed to "observer" when the install never configured one. An explicit
      auth_role that differs from the configured default is an override -
      accepted only when the calling actor is an approver (HUMAN_ACTORS);
      anything less is self-promotion.
    - `actor` resolves from [overseer] actor.<functional_role>.<auth_role>,
      the install's stable queue actor for the pair, falling back to
      _actor_for's `<entity>-<install suffix>` derivation when unmapped. A
      configured actor still goes through _actor_is_properly_reserved - a
      map typo can never mint a worker token carrying a delegate's or
      Robert's name.

    The record goes through enroll() - this registry stays the single source
    of truth - and carries functional_role alongside the install it belongs to.
    """
    functional_role = str(functional_role or "").strip()
    if not _FUNCTIONAL_ROLE_RE.match(functional_role):
        raise EntityTokenError(
            f"functional_role {functional_role!r} must be a safe slug - lowercase "
            "letters, digits and dashes, 20 chars max (triage, review, project)")
    install = str(install or "").strip()
    if not install:
        raise EntityTokenError("enroll_overseer needs the install name "
                               "([install].name) the entity belongs to")
    overseer = _overseer_config()
    default_role = _overseer_auth_default(overseer, functional_role)
    if auth_role is None:
        auth_role = default_role
    else:
        auth_role = str(auth_role).strip()
        if auth_role not in ROLES:
            raise EntityTokenError(f"auth_role must be one of {ROLES} (got {auth_role!r})")
        if auth_role != default_role:
            caller = _caller_actor()
            if caller not in qb.HUMAN_ACTORS:
                raise EntityTokenError(
                    f"auth_role {auth_role!r} overrides the configured [overseer] "
                    f"auth.{functional_role} default ({default_role!r}); only an "
                    f"approver actor may mint that and the calling actor {caller!r} "
                    f"is not one of {sorted(qb.HUMAN_ACTORS)}")
    actor = _overseer_actor_map(overseer, functional_role, auth_role)
    label = qb.INSTALL_SUFFIXES.get(install, install)
    for _attempt in range(8):
        entity = f"{functional_role}-{label}-{secrets.token_hex(3)}"
        resolved = actor or _actor_for(entity, auth_role, None)[0]
        try:
            token = enroll(state_dir, entity, auth_role, install=install,
                           actor=resolved, functional_role=functional_role)
        except EntityTokenError as exc:
            if "already enrolled" in str(exc):
                continue
            raise
        return token, entity
    raise EntityTokenError("enroll_overseer could not mint a unique entity suffix")


def resolve_entity(state_dir: Path, token: str) -> dict | None:
    """The full registry record for `token` - entity, actor, install, role,
    functional_role, created_at - under the same fail-closed rules resolve()
    runs. Records enrolled before functional_role existed report "" for it."""
    rec = resolve(state_dir, token)
    if rec is not None:
        rec.setdefault("functional_role", "")
    return rec
