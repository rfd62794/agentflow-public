"""`agentflow overseer` entity verbs: join/whoami/list/leave, the entity-lease
verbs claim/release/handoff, the IDE's cheap "please beat now" signal, and the
one-time legacy-scratch migration.

Thin wrappers over agentflow_loop.entity_leases, agentflow_loop.overseer_entities
and directive_queue_mcp.entity_tokens - the multi-instance spec
(docs/superpowers/specs/2026-10-07-multi-instance-ide-overseer-design.md
§3/§8/§9/§11) verbs IDE/CLI entities use to join the install, serialize who
acts on a queue row or a child run, and ask the resident driver for a beat.
Not a top-level command: overseer.py registers these sub-verbs under
`overseer` and delegates dispatch here.
"""

import json
import os
import sys
import time
from datetime import datetime, timezone

_KINDS = ("row", "signal", "child")

#: The auth roles that may `signal` (spec §11): "worker or above" - an observer
#: is read-only and is refused.
_SIGNAL_ROLES = ("worker", "delegate", "approver")

#: The entity's own record of what it asked for:
#: <state_dir>/entities/<entity>/pending_signals.jsonl, bounded to the last
#: PENDING_SIGNALS_MAX lines so it stays small.
PENDING_SIGNALS_FILE = "pending_signals.jsonl"
PENDING_SIGNALS_MAX = 50

#: The authorization roles `join --auth` accepts - the same tuple
#: entity_tokens.ROLES defines (kept literal so parser construction needs no
#: queue import).
_AUTH_ROLES = ("observer", "worker", "delegate", "approver")


def add_parsers(ovsub) -> None:
    """Register the entity verbs under `agentflow overseer`'s subparser."""
    jn = ovsub.add_parser("join", help="enroll this IDE/CLI instance as an overseer "
                                       "entity: mints the bearer token, writes "
                                       "entities/<entity>/session.json and hello's "
                                       "the hub (the token prints once)")
    jn.add_argument("--role", required=True, metavar="FUNCTIONAL_ROLE",
                    help="the job this instance does (triage, review, project...) - "
                         "the auth role resolves from [overseer] auth.<role>")
    jn.add_argument("--auth", default=None, choices=_AUTH_ROLES,
                    metavar="AUTH_ROLE",
                    help="override the configured [overseer] auth.<role> default - "
                         "only an existing approver actor may mint that")

    who = ovsub.add_parser("whoami", help="this entity's record: identity, roles, "
                                          "actor, install and presence lease")
    who.add_argument("--entity", default="",
                     help="defaults to AGENTFLOW_ENTITY, then the install's only "
                          "session.json")

    ls = ovsub.add_parser("list", help="live entities: the hub presence table plus "
                                       "this install's local sessions and lease "
                                       "holders")
    ls.add_argument("--install", default="", metavar="NAME",
                    help="only entities of this install (name or short suffix)")

    lv = ovsub.add_parser("leave", help="end this entity's presence and release "
                                        "its entity leases in one locked pass")
    lv.add_argument("--entity", default="",
                    help="defaults to AGENTFLOW_ENTITY, then the install's only "
                         "session.json")

    ovsub.add_parser("migrate-legacy-scratch",
                     help="one-time copy of the checkout's .devin-scratch overseer "
                          "files into entities/<install>-resident-driver/scratch/ "
                          "with a migration.json ledger; idempotent, never moves "
                          "the originals")
    cl = ovsub.add_parser("claim", help="take an entity lease - row/child keys are "
                                        "<repo>/<file>, signal's is <install>; refused "
                                        "when another entity already holds it")
    cl.add_argument("kind", choices=_KINDS)
    cl.add_argument("key", help="row/child: <repo>/<file>; signal: <install>")
    cl.add_argument("--entity", required=True, help="the claiming entity's slug")
    cl.add_argument("--ttl-s", type=int, default=None,
                    help="lease seconds (default 300 for row/child, 60 for signal; "
                         "capped at the claims ceiling)")

    rel = ovsub.add_parser("release", help="drop an entity lease you hold "
                                           "(only the holder releases)")
    rel.add_argument("kind", choices=_KINDS)
    rel.add_argument("key", help="row/child: <repo>/<file>; signal: <install>")
    rel.add_argument("--entity", required=True, help="the releasing entity's slug")

    ho = ovsub.add_parser("handoff", help="transfer row/child leases to a live "
                                          "entity - refused when the target holds "
                                          "no live presence lease")
    ho.add_argument("entities", nargs="+",
                    metavar="ENTITY",
                    help="`handoff <target>` moves the current entity's leases; "
                         "`handoff <from> <to>` names both (source still needs a "
                         "live target)")

    sig = ovsub.add_parser("signal", help="ask the resident driver for a beat now: takes "
                                          "the entity-signal lease and appends a line to "
                                          "the entity's pending_signals.jsonl - it never "
                                          "runs a beat or opens a devin acp session")
    sig.add_argument("--entity", required=True,
                     help="the signaling entity's slug (its session.json carries "
                          "the auth role and presence lease this verb checks)")
    sig.add_argument("--reason", default="",
                     help="why a beat is wanted; recorded on the pending-signals line")


def dispatch(args, settings) -> int:
    """Run the entity verb named by args.overseer_cmd; `settings` is overseer.py's
    loaded config - state_dir and name are all these verbs need (`signal` also
    reads pulse.min_signal_interval_s for its per-entity rate limit)."""
    from agentflow_loop import entity_leases, overseer_entities as oe
    try:
        if args.overseer_cmd == "join":
            return _join(args, settings, oe)
        if args.overseer_cmd == "whoami":
            return _whoami(args, settings, oe)
        if args.overseer_cmd == "list":
            return _list(args, settings, oe)
        if args.overseer_cmd == "leave":
            return _leave(args, settings, oe, entity_leases)
        if args.overseer_cmd == "migrate-legacy-scratch":
            return _migrate_legacy_scratch(args, settings, oe)
        if args.overseer_cmd == "claim":
            return _claim(args, settings, entity_leases)
        if args.overseer_cmd == "release":
            return _release(args, settings, entity_leases)
        if args.overseer_cmd == "signal":
            return _signal(args, settings, entity_leases)
        return _handoff(args, settings, entity_leases)
    except (entity_leases.EntityLeaseError, oe.OverseerEntityError,
            ValueError) as exc:
        print(f"overseer {args.overseer_cmd}: {exc}", file=sys.stderr)
        return 1


def _current_entity(state_dir, explicit: str = "") -> str:
    """The entity this call speaks for: --entity first, then AGENTFLOW_ENTITY
    (what an IDE pane stamps into its shell), then the install's only
    session.json - a one-entity install needs no flag. "" when it cannot be
    resolved; callers print the refusal."""
    from agentflow_loop import overseer_entities as oe
    name = str(explicit or "").strip() \
        or str(os.environ.get("AGENTFLOW_ENTITY") or "").strip()
    if name:
        return oe._entity(name)
    known = oe.sessions(state_dir)
    return next(iter(known)) if len(known) == 1 else ""


def _hub_hello(session: dict, settings) -> dict:
    """One presence heartbeat for a joining entity; returns the stored hub row
    ({entity, actor, kind, install, lease_expires_at}) so session.json can stamp
    the lease the hub granted. Raises MailboxError when no hub is configured or
    reachable - join still writes the session, presence simply starts empty."""
    from directive_queue_mcp import mailbox_client
    mb = mailbox_client.settings(block=mailbox_client.config_block(),
                                 actor=str(session.get("actor") or ""))
    if mb.problems:
        raise mailbox_client.MailboxError("; ".join(mb.problems))
    tok = mailbox_client.token(mb.token_file)
    return mailbox_client.hello(mb.hubs, tok, {
        "entity": session["entity"], "actor": session["actor"],
        "kind": "overseer", "install": session["install"],
        "capabilities": ["overseer-signal", "overseer-read"]})


def _hub_presence(settings) -> list[dict]:
    """Every live row on the hub's presence table; [] when no mailbox is
    configured or the hub is unreachable - `list` and `whoami` still render the
    local view, the hub half is best-effort."""
    from directive_queue_mcp import mailbox_client
    mb = mailbox_client.settings(block=mailbox_client.config_block(),
                                 actor=str(os.environ.get("AGENTFLOW_AGENT") or "")
                                 or "overseer-cli")
    if mb.problems:
        return []
    try:
        return mailbox_client.presence(mb.hubs, mailbox_client.token(mb.token_file))
    except Exception:                                            # noqa: BLE001
        return []


def _install_matches(recorded: str, want: str) -> bool:
    """`list --install` accepts the configured name or its short suffix -
    `personal-laptop` and `laptop` name the same install."""
    from directive_queue_mcp import queue_block as qb
    recorded, want = str(recorded or "").strip(), str(want or "").strip()
    if not want:
        return True
    return recorded == want or qb.INSTALL_SUFFIXES.get(recorded) == want \
        or qb.INSTALL_SUFFIXES.get(want) == recorded


def _join(args, settings, oe) -> int:
    """`overseer join --role <functional> [--auth <auth>]`: enroll this instance
    through entity_tokens.enroll_overseer - the registry stays the one source of
    truth and the auth-role override refusal rules live there. Then write the
    entity's session.json, hello the hub, and print the bearer token once."""
    from directive_queue_mcp import entity_tokens, ids
    install = str(getattr(settings, "name", "") or "")
    token, entity = entity_tokens.enroll_overseer(
        settings.state_dir, args.role, install, auth_role=args.auth)
    rec = entity_tokens.resolve_entity(settings.state_dir, token) or {}
    agent_id = ids.new_id()
    actor = str(rec.get("actor") or "")
    session = {"entity": entity,
               "functional_role": str(rec.get("functional_role") or args.role),
               "auth_role": str(rec.get("role") or ""),
               "actor": actor,
               "install": str(rec.get("install") or install),
               "agent_id": agent_id,
               "cursor_name": f"{actor}-{agent_id[-6:].lower()}" if actor else "",
               "hello_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "lease_expires_at": ""}
    _export_entity_mailbox_identity(session)
    try:
        row = _hub_hello(session, settings)
        session["lease_expires_at"] = str(row.get("lease_expires_at") or "")
        hello_note = f"presence registered until {session['lease_expires_at']}"
    except Exception as exc:                                    # noqa: BLE001
        hello_note = f"presence not registered ({exc}) - the entity's next " \
            "signal-capable verb re-checks it"
    oe.write_session(settings.state_dir, session)
    print(f"joined as {entity}")
    print(f"auth_role: {session['auth_role']}  actor: {actor}")
    print(f"token: {token}")
    print("store the token - it is shown once")
    print(hello_note)
    return 0


def _whoami(args, settings, oe) -> int:
    """`overseer whoami`: the six-field record ({entity, functional_role,
    auth_role, actor, install, lease_expires_at}) from session.json, with the
    hub's presence row overlaid when it is live - the hub copy is authoritative
    for how long this entity still counts as present."""
    entity = _current_entity(settings.state_dir, getattr(args, "entity", ""))
    if not entity:
        print("overseer whoami: no entity resolved - pass --entity, set "
              "AGENTFLOW_ENTITY, or join first", file=sys.stderr)
        return 1
    session = oe.read_session(settings.state_dir, entity)
    try:
        oe.project_events(settings.state_dir)
    except Exception:                                            # noqa: BLE001
        pass
    row = next((r for r in _hub_presence(settings)
                if str(r.get("entity") or "") == entity), None)
    lease = str((row or {}).get("lease_expires_at")
                or session.get("lease_expires_at") or "")
    for key in ("entity", "functional_role", "auth_role", "actor", "install"):
        print(f"{key}: {session.get(key) or ''}")
    print(f"lease_expires_at: {lease}")
    print(f"present: {'yes' if row else 'no hub row'}")
    try:
        from agentflow_loop import session_identity
        print(f"session: {session_identity.derive().label}  (`overseer sessions` lists "
              "the live lease holders)")
    except Exception as exc:                                     # noqa: BLE001
        print(f"session: unavailable ({type(exc).__name__})", file=sys.stderr)
    return 0


def _list(args, settings, oe) -> int:
    """`overseer list [--install <name>]`: one line per live entity - the hub
    presence table (the multi-install view) merged with this install's local
    session.json files and entity-lease holders (the always-available view)."""
    from agentflow_loop import leases
    rows: dict[str, dict] = {}

    def rec_for(name: str) -> dict:
        return rows.setdefault(name, {"entity": name, "install": "", "actor": "",
                                      "role": "", "kind": "", "present": False,
                                      "lease_expires_at": "", "leases": []})

    for row in _hub_presence(settings):
        name = str(row.get("entity") or "")
        if not name:
            continue
        rec = rec_for(name)
        rec.update(install=str(row.get("install") or rec["install"]),
                   actor=str(row.get("actor") or rec["actor"]),
                   kind=str(row.get("kind") or ""), present=True,
                   lease_expires_at=str(row.get("lease_expires_at") or ""))
    try:
        held = leases.load(settings.state_dir)
    except Exception:                                            # noqa: BLE001
        held = {}
    for ck, entry in held.items():
        if not str(entry.get("kind") or "").startswith("entity-"):
            continue
        holder = str(entry.get("holder") or "")
        if holder:
            rec_for(holder)["leases"].append(ck)
    for name, session in oe.sessions(settings.state_dir).items():
        rec = rec_for(name)
        rec["install"] = rec["install"] or str(session.get("install") or "")
        rec["actor"] = rec["actor"] or str(session.get("actor") or "")
        rec["role"] = str(session.get("auth_role") or "")
        rec["lease_expires_at"] = rec["lease_expires_at"] \
            or str(session.get("lease_expires_at") or "")
    want = str(getattr(args, "install", "") or "")
    for name in sorted(rows):
        rec = rows[name]
        if not _install_matches(rec["install"], want):
            continue
        held_list = f"  leases={','.join(sorted(rec['leases']))}" if rec["leases"] else ""
        expires = f"  until {rec['lease_expires_at']}" if rec["lease_expires_at"] else ""
        present = "present" if rec["present"] else "no-hub-row"
        print(f"{name}  install={rec['install'] or '-'}  actor={rec['actor'] or '-'}  "
              f"role={rec['role'] or '-'}  {present}{expires}{held_list}")
    try:
        oe.project_events(settings.state_dir)
    except Exception:                                            # noqa: BLE001
        pass
    return 0


def _leave(args, settings, oe, el) -> int:
    """`overseer leave`: end the current entity's presence and release every
    entity-* lease it holds - the releases land in one leases.locked() pass so
    nothing it owned can wake up attributed to a departed instance. The hub's
    presence row lapses on its own ttl; session.json's stamp is what ends the
    local view of it."""
    entity = _current_entity(settings.state_dir, getattr(args, "entity", ""))
    if not entity:
        print("overseer leave: no entity resolved - pass --entity, set "
              "AGENTFLOW_ENTITY, or join first", file=sys.stderr)
        return 1
    session = oe.read_session(settings.state_dir, entity)
    released = el.release_entity_leases(settings.state_dir, entity)
    try:
        oe.project_events(settings.state_dir, entity=entity)
    except Exception:                                            # noqa: BLE001
        pass
    session["lease_expires_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    oe.write_session(settings.state_dir, session)
    print(f"left {entity}: released {released} lease(s); presence ended "
          "(the hub row lapses on its own ttl)")
    return 0


def _migrate_legacy_scratch(args, settings, oe) -> int:
    """`overseer migrate-legacy-scratch`: copy the checkout's singleton-era
    .devin-scratch overseer files into the resident-driver entity namespace -
    a copy, never a move, with the migration.json ledger recording source
    paths and sha256 checksums. A second run sees the ledger and is a no-op."""
    from agentflow_loop.config import REPO_ROOT
    install = str(getattr(settings, "name", "") or "")
    entity = oe.resident_driver_entity(install)
    entity_dir = oe.entity_state_dir(settings.state_dir, entity)
    scratch_dir = REPO_ROOT / ".devin-scratch"
    ledger_path = entity_dir / "migration.json"
    already = False
    if ledger_path.is_file():
        try:
            already = oe._ledger_matches(
                json.loads(ledger_path.read_text(encoding="utf-8")), scratch_dir)
        except (OSError, ValueError):
            already = False
    ledger = oe.copy_legacy_scratch(scratch_dir, settings.state_dir, install)
    dest = entity_dir / "scratch"
    files = ledger.get("files") or []
    if already:
        print(f"already migrated (ledger at {entity_dir / 'migration.json'})")
    else:
        print(f"migrated {len(files)} file(s) into {dest}")
    for f in files:
        print(f"  {f['source']} -> {f['dest']}  "
              f"sha256={str(f['sha256'])[:12]}…  {f['bytes']} bytes")
    return 0


def _claim(args, settings, el) -> int:
    kwargs = {} if args.ttl_s is None else {"ttl_s": args.ttl_s}
    if args.kind == "signal":
        ok = el.claim_entity_signal(settings.state_dir, args.entity, args.key, **kwargs)
        ck = f"{el.ENTITY_SIGNAL}:{args.key}"
    else:
        repo, sep, file = args.key.partition("/")
        if not sep or not repo.strip() or not file.strip():
            print(f"overseer claim: a {args.kind} key is <repo>/<file>",
                  file=sys.stderr)
            return 2
        claim = el.claim_entity_row if args.kind == "row" else el.claim_entity_child
        ok = claim(settings.state_dir, args.entity, repo, file, **kwargs)
        ck = f"entity-{args.kind}:{repo}/{file}"
    if ok:
        print(f"{args.entity} holds {ck}")
        return 0
    holder = _holder(settings.state_dir, ck)
    if args.kind == "signal":
        # spec section 11: simultaneous signals coalesce - the first lease wins
        # and the second is a no-op with this message back.
        print(f"coalesced into signal from {holder or 'another entity'}")
        return 0
    print(f"{ck} is held by {holder or 'another entity'} - claim refused",
          file=sys.stderr)
    return 1


def _release(args, settings, el) -> int:
    kind = f"entity-{args.kind}"
    if el.release_entity_lease(settings.state_dir, args.entity, kind, args.key):
        print(f"released {kind}:{args.key}")
        return 0
    print(f"{kind}:{args.key} is held by another entity - only the holder releases",
          file=sys.stderr)
    return 1


def _handoff(args, settings, el) -> int:
    """`handoff <target>` moves the CURRENT entity's row/child leases (the
    session-oriented form the spec §8 calls for); `handoff <from> <to>` names
    both explicitly. Either way the transfer is one leases.locked() pass and
    refuses a target with no live presence lease."""
    entities = list(args.entities or [])
    if len(entities) == 1:
        from_entity = _current_entity(settings.state_dir)
        if not from_entity:
            print("overseer handoff: no source entity resolved - pass "
                  "<from> <to>, or set AGENTFLOW_ENTITY/join first",
                  file=sys.stderr)
            return 1
        to_entity = entities[0]
    elif len(entities) == 2:
        from_entity, to_entity = entities
    else:
        print("overseer handoff: expected <target> or <from> <to>",
              file=sys.stderr)
        return 2
    moved = el.handoff_entity_leases(settings.state_dir, from_entity, to_entity)
    print(f"handed off {moved} lease(s): {from_entity} -> {to_entity}")
    return 0


def _holder(state_dir, ck: str) -> str:
    """The live holder of `ck` for the refusal message; "" when unreadable -
    the refusal itself is already decided, this only names who won."""
    from agentflow_loop import leases
    try:
        return str(leases.load(state_dir).get(ck, {}).get("holder") or "")
    except Exception:                                        # noqa: BLE001
        return ""


def _signal(args, settings, el) -> int:
    """`overseer signal`: an entity's cheap "please beat now" (spec §9/§11) - a
    lease write and a pending-signals line, never an ACP session and never the
    beat itself. Only worker/delegate/approver auth roles with a live presence
    lease may signal; observers are read-only and refused."""
    from agentflow_loop import overseer_entities as oe
    entity = oe._entity(args.entity)
    session = _session_record(settings.state_dir, entity)
    if session is None:
        print(f"overseer signal: no session.json for {entity} - the entity has "
              "not hello'd on this install", file=sys.stderr)
        return 1
    role = str(session.get("auth_role") or "")
    if role not in _SIGNAL_ROLES:
        print(f"overseer signal: {entity} holds auth_role {role or '?'!r} - "
              f"only {', '.join(_SIGNAL_ROLES)} may signal", file=sys.stderr)
        return 1
    if not el._presence_live(settings.state_dir, entity, time.time()):
        print(f"overseer signal: {entity} holds no live presence lease - hello "
              "again before signaling", file=sys.stderr)
        return 1
    interval = _signal_interval(settings)
    ago = _signal_age(settings.state_dir, entity, time.time())
    if ago is not None and ago < interval:
        print(f"overseer signal: rate-limited - {entity} signaled {int(ago)}s "
              f"ago and pulse.min_signal_interval_s is {int(interval)}s; the "
              "earlier signal still stands")
        return 0
    _export_entity_mailbox_identity(session)
    rec = {"entity": entity,
           "functional_role": str(session.get("functional_role") or ""),
           "reason": str(args.reason or ""),
           "ts": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    install = str(getattr(settings, "name", "") or "")
    ok = el.claim_entity_signal(settings.state_dir, entity, install)
    # the pending-signals line records the ask either way - a coalesced signal
    # still happened, it just folds into the first entity's live lease.
    _append_pending_signal(settings.state_dir, entity, rec)
    if ok:
        print("signaled")
        return 0
    holder = _holder(settings.state_dir, f"{el.ENTITY_SIGNAL}:{install}")
    print(f"coalesced into signal from {holder or 'another entity'}")
    return 0


def _signal_interval(settings) -> float:
    """pulse.min_signal_interval_s (default 60s): the per-entity signal floor -
    an IDE pane that double-pokes the driver costs one entry here, never a
    second beat."""
    pulse = getattr(settings, "pulse", None)
    try:
        return max(float(getattr(pulse, "min_signal_interval_s", 60) or 60), 0.0)
    except (TypeError, ValueError):
        return 60.0


def _signal_age(state_dir, entity: str, now: float) -> float | None:
    """Seconds since the entity's most recent pending-signals line; None when
    there is none or its ts cannot be parsed - a foreign-shaped line never
    rate-limits."""
    from agentflow_loop import overseer_entities as oe
    path = oe.entity_state_dir(state_dir, entity) / PENDING_SIGNALS_FILE
    try:
        lines = [line for line in path.read_text(encoding="utf-8").splitlines()
                 if line.strip()]
    except OSError:
        return None
    if not lines:
        return None
    try:
        then = datetime.fromisoformat(str(json.loads(lines[-1]).get("ts") or ""))
    except (ValueError, AttributeError, TypeError):
        return None
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    return now - then.timestamp()


def _session_record(state_dir, entity: str) -> dict | None:
    """The entity's session.json as a dict; None when absent, unreadable or not
    an object - the auth role and presence-lease stamp the signal gate checks
    live there (the entity's hello wrote them)."""
    from agentflow_loop import overseer_entities as oe
    try:
        session = json.loads(oe.entity_session_path(state_dir, entity)
                             .read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return session if isinstance(session, dict) else None


def _export_entity_mailbox_identity(session: dict) -> None:
    """Stamp the entity's mailbox identity onto this process's environment
    (spec §6): AGENTFLOW_AGENT is the stable actor, AGENTFLOW_AGENT_ID the ULID
    session.json recorded. Anything the process reads through mailbox_client
    after this resolves the entity's own per-agent cursor
    (<actor>-<id tail> = session.json's cursor_name); no custom mail_since
    store is created."""
    from directive_queue_mcp import ids
    actor = str(session.get("actor") or "")
    agent_id = str(session.get("agent_id") or "")
    if actor:
        os.environ["AGENTFLOW_AGENT"] = actor
    if agent_id:
        os.environ[ids.ENV_ID] = agent_id


def _append_pending_signal(state_dir, entity: str, rec: dict) -> None:
    """One line on the entity's pending_signals.jsonl, bounded to the last
    PENDING_SIGNALS_MAX lines."""
    from agentflow_loop import overseer_entities as oe
    path = oe.entity_state_dir(state_dir, entity) / PENDING_SIGNALS_FILE
    try:
        old = [line for line in path.read_text(encoding="utf-8").splitlines()
               if line.strip()]
    except OSError:
        old = []
    lines = (old + [json.dumps(rec, sort_keys=True)])[-PENDING_SIGNALS_MAX:]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
