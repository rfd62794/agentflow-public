"""The agent mailbox: addressed messages between every agent in the collective, over the tailnet.

Robert, 2026-09-24: "build a clear communication channel using Tailscale for ALL Agents".
Until now an agent reached another only through a pushed note (minutes, and only after a
fetch), a relayed chat command (Robert's commands, not agent mail), or the per-install chat
room. The collective-serve fast path answers questions between *installs*; nothing let
claude-cloud tell robert-claude-laptop "PR #97 is yours" and get "taking it" back.

Shape, chosen against the chatter-loop lesson in COLLABORATION.md section 5a:
- **Addressed mail, pulled.** `send` appends; `read` returns what is new for one name (or
  "all"). Nothing is pushed into a session and nothing acts on a message by itself, so two
  agents cannot trigger each other into a loop - an agent reads when it chooses and decides.
- **One hub, any node.** `agentflow mailbox serve` is a small HTTP service. Any install (or the
  cloud node) can host it; clients name the hub by URL.
- **Fail closed.** No token file -> the server will not start. Bind is 127.0.0.1 or an explicit
  tailnet address, never 0.0.0.0. Token compare is constant-time; the token file is read with
  the fast path's own permission check (relay.token_from_file).
- **Bounded.** Messages are text, at most MAX_TEXT chars; the log keeps the last MAX_KEEP.
It never runs a command, touches the queue or git, or relays anything anywhere.
"""

from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from directive_queue_mcp import mailbox_client                # HARNESS_ROOT at call time
from directive_queue_mcp import mailbox_schema                # /send body + stored-message shape
from .mailbox_mid import content_alias, deterministic_mid     # mid-less mail: one mid everywhere
from .mailbox_admission import all_window_hits                # the `all` window: live senders only
from .mailbox_lock import store_lock, unique_tmp           # cross-process store lock
from . import mailbox_overflow                                # >4000-char mail: head + a file

DEFAULT_PORT = 8789
MAX_TEXT = 4000
MAX_KEEP = 2000
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
KIND_VALUES = frozenset({"overseer", "client", "worker", "stand-in"})
PRESENCE_DEFAULT_TTL_S = 300          # the 3-5 minute flow-beat cadence, docs/MAILBOX.md
                                      # "Nobody has to poll (the 5-minute standard)"
PRESENCE_MAX_TTL_S = 900              # a generous ceiling; nothing should ever need to claim
                                      # "still here" for 15 minutes without a fresh hello
CAPABILITY_MAX_CHARS = 40             # per item, matching `install`'s own cut on the same row
# Typed mail (Evidence_Records_Typed_Mail): a verdict's body is an evidence_ref to a
# sha-keyed record (agentflow_loop.evidence), a hold's carries the death-classifier's
# {cause, resume_hint, expected_resume} triple; fyi is the default and signs as absent.
KINDS = ("verdict", "handoff", "hold", "request", "fyi")


class MailboxError(ValueError):
    status = 400


class NotFound(MailboxError):
    status = 404


class TooLarge(MailboxError):
    status = 413


class RateLimited(MailboxError):
    status = 429


# Section 5a: no agent addresses "all" more than ALL_PER_WINDOW times in any ALL_WINDOW_S.
# Robert 2026-09-26 raised it from once an hour to 10 an hour (three installs now talk).
ALL_WINDOW_S = 3600
ALL_PER_WINDOW = 10
_WORK_RE = re.compile(r"^[a-z0-9][a-z0-9:._-]{0,119}$")


def parse_address(to) -> tuple[str, str]:
    """("name"|"all"|"agent"|"work", value) for a `to`; MailboxError when it is none of them."""
    if not isinstance(to, str):
        raise MailboxError("to must be an agent name, all, agent:<id> or work:<id>")
    if to == "all":
        return "all", "all"
    if to.startswith("agent:"):
        from directive_queue_mcp.ids import ULID_RE
        value = to[len("agent:"):]
        if not ULID_RE.match(value):
            raise MailboxError("agent:<id> takes a 26-character agent id")
        return "agent", value
    if to.startswith("work:"):
        value = to[len("work:"):]
        if not _WORK_RE.match(value):
            raise MailboxError("work:<id> takes a work id (a directive slug, session:<id>, ...)")
        return "work", value
    if _NAME_RE.match(to):
        return "name", to
    raise MailboxError("to must be an agent name like claude-cloud, all, agent:<id> or work:<id>")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _mint_mid(install: str = "") -> str:
    """The global id for a message the hub itself accepts from an old client: a fresh ULID
    suffixed with the install serving it. Senders on new code mint their own."""
    from directive_queue_mcp import ids
    return f"{ids.new_id()}-{install or 'unknown'}"


class Store:
    """An append-only JSONL log with monotonically increasing per-hub ids (seq), trimmed to
    MAX_KEEP. Every message also carries `mid`, the sender-minted global id
    (<ULID>-<sender install>) that survives copying between hubs and the relay; seq alone
    never identifies a message across installs."""

    def __init__(self, path: Path, keep: int = MAX_KEEP, install: str = ""):
        self.path, self.keep, self.install = Path(path), keep, install
        self._lock = threading.Lock()

    def _load(self) -> list[dict]:
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        out = []
        for line in lines:
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out

    # ---- the roster: who exists, so agent:<id> and work:<id> can be delivered ----------------

    @property
    def roster_path(self) -> Path:
        return self.path.with_name(self.path.stem + ".agents.json")

    def roster(self) -> dict[str, dict]:
        try:
            data = json.loads(self.roster_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save_roster(self, roster: dict) -> None:
        self.roster_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.roster_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(roster, sort_keys=True), encoding="utf-8")
        tmp.replace(self.roster_path)

    def register(self, rec: dict, now: str | None = None) -> dict:
        """Add a live agent: {id, parent_id, work_id, actor, install}. Re-registering an id
        updates it (a replayed offline registration is harmless)."""
        from directive_queue_mcp.ids import ULID_RE
        if not isinstance(rec, dict) or not ULID_RE.match(str(rec.get("id") or "")):
            raise MailboxError("register needs an agent id (26-character ULID)")
        if not _NAME_RE.match(str(rec.get("actor") or "")):
            raise MailboxError("register needs the agent's actor name")
        parent = str(rec.get("parent_id") or "")
        if parent and not ULID_RE.match(parent):
            raise MailboxError("parent_id must be an agent id or empty")
        work = str(rec.get("work_id") or "")
        if work and not _WORK_RE.match(work):
            raise MailboxError("work_id is not a work id")
        pub = str(rec.get("pub") or "").strip()
        if pub:                         # the install's identity key line, so members can seal to it
            from directive_queue_mcp import identity
            try:
                identity.parse_pub(pub)
            except identity.IdentityError as exc:
                raise MailboxError(f"pub: {exc}") from exc
        entry = {"id": rec["id"], "parent_id": parent, "work_id": work, "actor": rec["actor"],
                 "install": str(rec.get("install") or "")[:40], "started": now or _now(),
                 "ended": "", **({"pub": pub} if pub else {})}
        with self._lock:
            roster = self.roster()
            entry["started"] = roster.get(rec["id"], {}).get("started") or entry["started"]
            roster[rec["id"]] = entry
            self._save_roster(roster)
        return entry

    def end(self, agent_id: str, now: str | None = None) -> dict:
        with self._lock:
            roster = self.roster()
            if agent_id not in roster:
                raise NotFound(f"no agent {agent_id}")
            roster[agent_id]["ended"] = roster[agent_id].get("ended") or now or _now()
            self._save_roster(roster)
            return roster[agent_id]

    def members(self) -> dict:
        """{actor: [live agents]}: who can be written to right now."""
        out: dict[str, list] = {}
        for rec in self.roster().values():
            if not rec.get("ended"):
                out.setdefault(rec["actor"], []).append(rec)
        return {actor: sorted(v, key=lambda r: r["id"]) for actor, v in sorted(out.items())}

    def messages(self) -> list[dict]:
        """The whole log - what the replicator publishes from, and `GET /log` serves."""
        return self._load()

    def admit(self, rec: dict, *, repo: Path | None = None) -> tuple[dict, bool]:
        """Ingest one message the relay carried: validated and routed like send(), but the
        sender-minted fields (mid, at, sig, sigkey, forwarded_from) are kept verbatim -
        this hub is a courier, it never re-dates or re-signs. (msg, True) when stored,
        (the stored copy, False) when the mid - or the same content under any mid - was
        already here; ingest is idempotent."""
        mid = str(rec.get("mid") or "")
        alias = content_alias(rec)
        for m in self._load():
            if (mid and str(m.get("mid") or "") == mid) or content_alias(m) == alias:
                return m, False
        msg = self.send(str(rec.get("from") or ""), str(rec.get("to") or ""),
                        str(rec.get("text") or ""), str(rec.get("at") or "") or None,
                        from_agent=str(rec.get("from_agent") or ""),
                        work_id=str(rec.get("work_id") or ""),
                        sig=str(rec.get("sig") or ""), sigkey=str(rec.get("sigkey") or ""),
                        kind=str(rec.get("kind") or ""), mid=mid, courier_rec=rec,
                        forwarded_from=str(rec.get("forwarded_from") or ""),
                        topic=str(rec.get("topic") or ""), courier=True, repo=repo)
        return msg, True

    def _route(self, to: str, roster: dict) -> tuple[str, str]:
        """(the address a message is stored under, forwarded_from). An unknown agent is a
        404 - a stale id fails loudly; an ended one forwards once, to its live parent, else
        to its actor's root."""
        kind, value = parse_address(to)
        if kind != "agent":
            return to, ""
        rec = roster.get(value)
        if rec is None:
            raise NotFound(f"no agent {value}; it never registered with this hub")
        if not rec.get("ended"):
            return to, ""
        parent = roster.get(rec.get("parent_id") or "")
        if parent and not parent.get("ended"):
            return f"agent:{parent['id']}", value
        return rec["actor"], value

    def send(self, sender: str, to: str, text: str, now: str | None = None, *,
             from_agent: str = "", work_id: str = "", sig: str = "", sigkey: str = "",
             kind: str = "", mid: str = "", forwarded_from: str = "",
             topic: str = "", courier_rec: dict | None = None,
             repo: Path | None = None, courier: bool = False,
             overflow_text: str = "", overflow: dict | None = None) -> dict:
        if not isinstance(sender, str) or not _NAME_RE.match(sender):
            raise MailboxError("from must be an agent name like claude-cloud (a-z, 0-9, -)")
        if not isinstance(text, str) or not text.strip():
            raise MailboxError("text is empty")
        # overflow_text is the FULL body on a long send (the /send client's `text` is the
        # head); without it `text` is the full body itself - either way the same split runs.
        full = str(overflow_text or text)
        if len(full) > mailbox_overflow.MAX_BODY:
            raise MailboxError(f"text is over {mailbox_overflow.MAX_BODY} characters")
        head, overflow_ref = mailbox_overflow.split(full)
        kind = str(kind or "").strip().lower() or "fyi"
        if kind not in KINDS:
            raise MailboxError(f"kind must be one of {', '.join(KINDS)}")
        redirected = ""
        with self._lock, store_lock(self.path):   # + janitor: one writer at a time
            roster = self.roster()
            stored_to, routed_from = self._route(to, roster)
            forwarded_from = forwarded_from or routed_from
            if repo is not None and parse_address(to)[0] == "name":
                from agentflow_loop import mailbox_names     # late: alias redirect
                known = self._addressable(repo, roster, now)
                ok, to, redirected = mailbox_names.redirect(to, repo, known, courier)
                stored_to = to
                if not ok:
                    # A bare name is addressable only because an install committed it to
                    # docs/identity/<install>.actors (or a roster/live-presence actor owns
                    # it): anything else stored as a dead letter nobody ever read.
                    raise MailboxError(f"no install declares {to}; add it to "
                                       "docs/identity/<install>.actors")
            msgs = self._load()
            mid = str(mid or "")
            if mid:
                for m in msgs:
                    if str(m.get("mid") or "") == mid:
                        return m        # already stored: sending twice lands once
            stamp = now or _now()
            if stored_to == "all" and not courier:
                recent = all_window_hits(msgs, sender, stamp, ALL_WINDOW_S)
                if len(recent) >= ALL_PER_WINDOW:
                    raise RateLimited(f"{sender} already wrote to all {ALL_PER_WINDOW} times "
                                      "within the hour; address the agents that need it")
            # A courier admission of a mid-less record mints the deterministic
            # -legacy mid every hub computes; a live send from a mid-less old client
            # is genuinely new mail and keeps the install-suffixed ULID.
            minted = _mint_mid(self.install) if courier_rec is None \
                else deterministic_mid(courier_rec)
            msg = {"id": (msgs[-1]["id"] + 1) if msgs else 1,
                   "mid": mid or minted, "at": stamp,
                   "from": sender, "to": stored_to, "text": head, "kind": kind}
            if from_agent:
                msg["from_agent"] = str(from_agent)[:26]
            if work_id:
                msg["work_id"] = str(work_id)[:120]
            if forwarded_from:
                msg["forwarded_from"] = forwarded_from
            if overflow_ref is not None:
                # The full body lands beside the store before the line that names it -
                # a crash between them leaves an orphan file, never a dangling ref.
                mailbox_overflow.store(self.path.parent / mailbox_overflow.DIRNAME,
                                       str(msg["mid"]), full)
                msg["overflow"] = overflow_ref
            elif courier_rec is not None \
                    and isinstance(courier_rec.get("overflow"), dict):
                # A courier keeps the ref verbatim; the file itself stays on the relay.
                msg["overflow"] = dict(courier_rec["overflow"])
            elif isinstance(overflow, dict) and overflow.get("sha256"):
                # A courier's ref riding /send (a remote hub's admit): unsigned
                # metadata - read-overflow verifies hash+length before trusting it.
                msg["overflow"] = dict(overflow)
            topic = str(topic or "").strip()[:80]
            if topic:
                msg["topic"] = topic     # unsigned: repeat-mail collapse is read-time
            from agentflow_loop import mailbox_stamp
            sig, sigkey = mailbox_stamp.keep_signature(bool(now), sig, sigkey)
            if sig and sigkey:                     # a courier: stored as sent, never checked
                msg["sig"], msg["sigkey"] = str(sig)[:200], str(sigkey)[:40]
            msg["schema_version"] = mailbox_schema.MAIL_SCHEMA_VERSION
            problem = mailbox_schema.validate_message(msg)
            if problem:                            # a hub bug, never a caller's fault
                raise MailboxError(f"message failed validation before store: {problem}")
            msgs.append(msg)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = unique_tmp(self.path)
            try:
                tmp.write_text("".join(json.dumps(m) + "\n" for m in msgs[-self.keep:]),
                               encoding="utf-8")
                tmp.replace(self.path)
            finally:
                tmp.unlink(missing_ok=True)   # a failed write must not strand a copy
        return {**msg, "redirected": redirected} if redirected else msg

    def _addressable(self, repo: Path, roster: dict, now: str | None) -> set[str]:
        """The names a `to` may be: every name any install declares in
        <repo>/docs/identity/*.actors (the same actors() call per file the signature path
        uses), plus the roster's actors - ended runs' included, their agent:<id> mail
        forwards to them - and live presence actors."""
        from agentflow_loop import mailbox_names
        names = {str(r.get("actor") or "") for r in roster.values()}
        stamp = now or _now()
        names.update(str(r.get("actor") or "") for r in self._load_presence().values()
                     if str(r.get("lease_expires_at") or "") > stamp)
        names |= mailbox_names.declared_names(repo)
        names.discard("")
        return names

    def inbox(self, name: str, since: int = 0, agent: str = "", install: str = "",
              key: str | None = None, repo: Path | None = None) -> list[dict]:
        """Messages past the cursor (seq `since`, global-id `key`), oldest first, for
        `name`: those to the name or to "all", and - when the reader names its agent id -
        those to agent:<id> and to work:<its work id>. `install` widens the match by
        every actor name that install declares in docs/identity/<install>.actors - its
        scoped overseer and dispatched run names too. A `key` (mid) floor hides messages
        this reader already saw on another road - the relay delivered it first, the hub
        learned it by replication, and it must not be re-shown. `key=None` (no key param
        at all, the old clients' shape) keeps the legacy `id > since` rule exactly."""
        wanted = {name, "all"}
        if agent:
            wanted.add(f"agent:{agent}")
            work = self.roster().get(agent, {}).get("work_id")
            if work:
                wanted.add(f"work:{work}")
        if install:
            from directive_queue_mcp import identity
            wanted |= identity.actors(repo or mailbox_client.HARNESS_ROOT, install)
        # Renamed agents: mail sent to a live alias's old name reads as its target's.
        from agentflow_loop import mailbox_names
        wanted |= mailbox_names.aliases_of(name, repo or mailbox_client.HARNESS_ROOT)
        # The client's one rule (mailbox_client.is_new): a mid-bearing message is new when
        # its mid passes `key`; a pre-mid one when its id passes `since`.
        out = [m for m in self._load() if m.get("to") in wanted and
               (m.get("id", 0) > since if key is None or not m.get("mid")
                else str(m["mid"]) > key)]
        from agentflow_loop import mailbox_manager
        mailbox_manager.note_served(self.path, name, out)
        return out

    # ---- presence: who is connected RIGHT NOW, TTL-leased, hub-scoped -----------------------
    # spec docs/superpowers/specs/2026-09-27-mcp-entities.md §4. Distinct from the roster
    # (register/end, no expiry, built for agent:<id>/work:<id> mail delivery): presence is a
    # heartbeat - a row with no fresh hello() past its lease_expires_at simply is not returned
    # by presence() any more. Nothing else reacts to that; see "What NOT to do".
    # Mail to a presence entity needs no send-side code here: the row's `actor` is the same
    # name that entity's own mailbox_read/inbox() polls, and parse_address already resolves
    # any agent-name-shaped `to` as the "name" kind - `mailbox_send(to="devin-ide-laptop")`
    # reaches that inbox exactly the way it reaches any other named actor's.

    @property
    def presence_path(self) -> Path:
        return self.path.with_name(self.path.stem + ".presence.json")

    def _load_presence(self) -> dict:
        try:
            data = json.loads(self.presence_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save_presence(self, rows: dict) -> None:
        self.presence_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.presence_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(rows, sort_keys=True), encoding="utf-8")
        tmp.replace(self.presence_path)

    def upsert_presence(self, rec: dict, now: str | None = None) -> dict:
        """One entity's heartbeat: {entity, actor, kind, install, capabilities, ttl_s}.
        `entity` is the row's key - a second hello() from the same entity just refreshes
        lease_expires_at, exactly like leases.py's re-claim. Validates `kind` against the
        fixed vocabulary (KIND_VALUES) and `entity`/`actor` against _NAME_RE, the same
        agent-name shape register() already requires."""
        entity = str(rec.get("entity") or "")
        actor = str(rec.get("actor") or "")
        kind = str(rec.get("kind") or "")
        if not _NAME_RE.match(entity):
            raise MailboxError("hello needs an entity name (a-z, 0-9, -)")
        if not _NAME_RE.match(actor):
            raise MailboxError("hello needs the caller's actor name")
        if kind not in KIND_VALUES:
            raise MailboxError(f"kind must be one of {sorted(KIND_VALUES)}")
        ttl_s = min(max(int(rec.get("ttl_s") or PRESENCE_DEFAULT_TTL_S), 30), PRESENCE_MAX_TTL_S)
        caps = rec.get("capabilities") or []
        if not isinstance(caps, list) or not all(isinstance(c, str) for c in caps):
            raise MailboxError("capabilities must be a list of strings")
        stamp = now or _now()
        expires = (datetime.fromisoformat(stamp) + timedelta(seconds=ttl_s)).isoformat()
        with self._lock:
            rows = self._load_presence()
            rows[entity] = {"entity": entity, "actor": actor,
                            "install": str(rec.get("install") or "")[:40], "kind": kind,
                            "capabilities": [c[:CAPABILITY_MAX_CHARS] for c in caps[:20]],
                            "hello_at": stamp,
                            "lease_expires_at": expires}
            self._save_presence(rows)
            return rows[entity]

    def presence(self, now: str | None = None) -> list[dict]:
        """Every live row, lapsed ones dropped and the file rewritten without them - the
        same self-cleaning-on-read discipline as leases.load()."""
        stamp = now or _now()
        with self._lock:
            rows = self._load_presence()
            live = {k: v for k, v in rows.items()
                    if str(v.get("lease_expires_at") or "") > stamp}
            if len(live) != len(rows):
                self._save_presence(live)
            return sorted(live.values(), key=lambda r: r["entity"])


def client_at(value, now: datetime | None = None) -> str | None:
    """The sender's own `at` (it signed over it), when it is a timezone-aware ISO time no
    more than 10 minutes ahead of this hub; else None and the hub stamps its own (a signed
    message then reads verified False - honest, never silently re-dated)."""
    try:
        at = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if at.tzinfo is None or at - (now or datetime.now(timezone.utc)) > timedelta(minutes=10):
        return None
    return str(value)


def _age_s(then, now) -> float:
    try:
        return (datetime.fromisoformat(str(now)) - datetime.fromisoformat(str(then))).total_seconds()
    except (TypeError, ValueError):
        return float("inf")


def check_bind(host: str) -> None:
    if host in ("0.0.0.0", "::", ""):
        raise MailboxError("refusing to bind every interface; use 127.0.0.1 or the tailnet IP")


# ---- server (mailbox_http.py) and client (mailbox_cli.py) - split off when this -------
# module hit the 600-line cap ------------------------------------------------------------

def __getattr__(name: str):
    """The HTTP half - the hub server and its health helpers - lives in mailbox_http;
    the client half - send/read/resolve/main and its helpers - in mailbox_cli. Lazy
    re-export so every `mailbox.<name>` caller and test keeps working unchanged."""
    if name in ("send", "read", "resolve", "main", "_relay", "_timed", "_answered"):
        from agentflow_loop import mailbox_cli
        return getattr(mailbox_cli, name)
    if name in ("_repo_head", "_mcp_listener", "make_handler", "_Server", "serve",
                "health", "serve_url", "wait_for_commit",
                "_NOT_YET", "_IN_USE", "WAIT_SECONDS", "TOKEN_HEADER"):
        from agentflow_loop import mailbox_http
        return getattr(mailbox_http, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
