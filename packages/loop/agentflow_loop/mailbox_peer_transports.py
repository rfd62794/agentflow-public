"""The per-install transport matrix: every road a message may ride, in order.

Mailbox_Peer_Replication_Directive (Robert, 2026-10-15): "Mail cannot continue to
depend on the Laptop... as devices come on and off, they spread sync, using the
live devices and other methods, NOT LAPTOP DEPENDENT."

There is no canonical authority. Each install holds its own mailbox store (the
hub's JSONL on a serving install, `<state_dir>/mailbox-local.jsonl` elsewhere);
the relay branch is the durable shared log; hubs and peer fastpaths are fast
caches; the spool drop is a file transport for installs that share a filesystem
drop but no live link. A send lands in the local store immediately, then every
live transport carries it - dedup by global id (`mid`) makes a second copy of
the same mail harmless, so fan-out is safe and a message carried by ANY road is
delivered. This matrix sits UNDER the existing `agentflow mailbox send`/`read`
and the MCP tools (mailbox_relay.send_any/read_any call it); callers see the
same signatures.

Transports, in order:
  local    - this install's own store file; always the first write.
  hub      - the configured `[mailbox] hub_url`s (a send lands on the first that
             accepts; a read merges every answering hub). A hub refusal is a
             mistake to fix, not a route - it still raises.
  relay    - the git relay branch; every enrolled install has it.
  fastpath - each `[collective]` peer's fastpath_url when it answers
             (POST/GET /mail on its collective-serve).
  spool    - `[mailbox.replication] spool_dir`: out/ for sends, in/ for drops.
"""

from __future__ import annotations

import json
import logging
import os
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

from .mailbox import Store
from directive_queue_mcp.mailbox_client import MailboxError

log = logging.getLogger(__name__)

LOCAL_STORE = "mailbox-local.jsonl"          # <state_dir>/ local store on non-hub installs
SPOOL_OUT, SPOOL_IN = "out", "in"            # spool_dir layout


class TransportError(RuntimeError):
    """One transport failed to carry - unreachable, or an answer that was not ok."""


def _stamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _state_dir(state_dir=None, env=None) -> Path | None:
    """The install's state dir: explicit, else config.load() on env's
    AGENTFLOW_CONFIG (or the process env). None when neither resolves - a bare
    checkout has no local store and no health file."""
    if state_dir:
        return Path(state_dir)
    cfg = (env or {}).get("AGENTFLOW_CONFIG") or os.environ.get("AGENTFLOW_CONFIG")
    try:
        from agentflow_loop import config
        return Path(config.load(Path(cfg) if cfg else None).state_dir)
    except Exception:                                        # noqa: BLE001
        return None


def local_store_path(block: dict, state_dir=None, env=None) -> Path | None:
    """This install's mailbox store: `[mailbox] store` when set (a serving
    install's hub store is the same file), else `<state_dir>/mailbox-local.jsonl`.
    None when neither resolves - a bare checkout keeps no store."""
    raw = str((block or {}).get("store") or "").strip()
    if raw:
        return Path(os.path.expandvars(os.path.expanduser(raw)))
    base = _state_dir(state_dir, env)
    return base / LOCAL_STORE if base else None


def local_store(block: dict, state_dir=None, install: str = "", env=None) -> Store | None:
    path = local_store_path(block, state_dir, env)
    return Store(path, install=install) if path else None


def hello_local(rec: dict, *, block=None, state_dir=None, install: str = "",
                env=None) -> dict:
    """Presence degrade: the install's own store answers hello() when no transport
    is live - the row is identical to what a hub would store."""
    store = local_store(block or {}, state_dir, install, env=env)
    if store is None:
        raise MailboxError("no local store: [mailbox] store or install state_dir needed")
    return store.upsert_presence(rec)


def hello_row(s, rec: dict, *, env=None) -> tuple[dict, str]:
    """(presence row, unreachable-reason) for the MCP hello(): the configured
    hub when it answers, else this install's own store - "unreachable" is a
    health line on the row, never a refusal. MailboxError only when nothing at
    all can hold the record (an identity problem, or no local store either)."""
    from directive_queue_mcp import mailbox_client
    if s.problems and any("identity" in p for p in s.problems):
        raise MailboxError("; ".join(s.problems))
    try:
        if not (s.hubs and s.token_file):
            raise MailboxError("; ".join(s.problems) or "no hub configured")
        return mailbox_client.hello(s.hubs, mailbox_client.token(s.token_file), rec), ""
    except MailboxError as exc:
        try:
            row = hello_local(rec, block=mailbox_client.config_block(env),
                              install=str(rec.get("install") or ""))
        except Exception as lex:                             # noqa: BLE001
            raise MailboxError(f"{exc}; and the local store: {lex}") from lex
        return row, str(exc)


# ---- the transports ---------------------------------------------------------------------

class LocalTransport:
    """The install's own mailbox store - written before any road is tried."""
    name = "local"

    def __init__(self, store):
        self.store = store

    def carry(self, mail: dict):
        self.store.admit(dict(mail))                 # courier semantics: verbatim, dedup on mid
        return str(mail.get("mid") or "")

    def inbox(self, agent: str, since=(0, "")) -> list[dict]:
        return self.store.inbox(agent, 0, key="")


class HubTransport:
    """The configured `[mailbox] hub_url`s - the fast cache when one answers."""

    name = "hub"

    def __init__(self, s, send=None, read=None):
        self.s, self._send, self._read = s, send, read

    def _token(self) -> str:
        from directive_queue_mcp import mailbox_client
        return mailbox_client.token(self.s.token_file)

    def carry(self, mail: dict):
        from directive_queue_mcp import mailbox_client
        send = self._send or mailbox_client.send
        full = str(mail.get("full") or mail["text"])
        return send(self.s.hubs, self._token(), str(mail["from"]), str(mail["to"]),
                    str(mail["text"]), from_agent=str(mail.get("from_agent") or ""),
                    work_id=str(mail.get("work_id") or ""),
                    at=str(mail.get("at") or ""), sig=str(mail.get("sig") or ""),
                    sigkey=str(mail.get("sigkey") or ""),
                    kind=str(mail.get("kind") or ""), mid=str(mail.get("mid") or ""),
                    topic=str(mail.get("topic") or ""),
                    overflow_text=full if full != mail["text"] else "")

    def inbox(self, agent: str, since=(0, "")) -> list[dict]:
        from directive_queue_mcp import mailbox_client
        if self._read is not None:
            return self._read(self.s, since)
        msgs, errors = mailbox_client.read_all(
            self.s.hubs, self._token(), agent, since[0], key=since[1],
            agent=self.s.agent_id, install=self.s.install)
        if errors and len(errors) >= len(self.s.hubs):
            raise TransportError("; ".join(errors))
        return msgs


class RelayTransport:
    """The git relay branch - the durable shared log every enrolled install has."""

    name = "relay"

    def __init__(self, branch, extra=()):
        self.branch, self.extra = branch, extra

    def carry(self, mail: dict):
        from . import mailbox_relay as mr
        signed = {k: mail[k] for k in ("at", "sig", "sigkey", "kind") if mail.get(k)}
        return mr.relay_send(self.branch, str(mail["from"]), str(mail["to"]),
                             str(mail.get("full") or mail["text"]),
                             signed=signed, mid=str(mail.get("mid") or ""),
                             topic=str(mail.get("topic") or ""), extra=self.extra)

    def inbox(self, agent: str, since=(0, "")) -> list[dict]:
        from . import mailbox_relay as mr
        from .mailbox_names import relay_inbox_lines
        lines = relay_inbox_lines(self.branch, agent)
        if not lines:
            mr.register(self.branch, agent)
        return [m for m in lines if not m.get(mr.REGISTER)]


class FastpathTransport:
    """One `[collective]` peer's collective-serve carrying mail: POST /mail admits
    the record into the peer's own store, GET /mail?to=<name> serves its view."""

    def __init__(self, install: str, url: str, token: str, urlopen=None):
        self.name = f"fastpath:{install}"
        self.url, self.token, self.urlopen = url.rstrip("/"), token, urlopen

    def _call(self, path: str, method: str = "GET", payload: dict | None = None) -> dict:
        from directive_queue_mcp import relay as fp
        try:
            status, body = fp.request(self.url + path, self.token, method=method,
                                      payload=payload, urlopen=self.urlopen)
        except Exception as exc:                               # noqa: BLE001
            raise TransportError(f"{self.name}: {exc}") from exc
        if status // 100 != 2:
            raise TransportError(f"{self.name}: HTTP {status}: "
                                 f"{body.get('error') or 'no body'}")
        return body

    def carry(self, mail: dict):
        self._call("/mail", method="POST", payload={"mail": dict(mail)})
        return str(mail.get("mid") or "")

    def inbox(self, agent: str, since=(0, "")) -> list[dict]:
        body = self._call("/mail?" + urllib.parse.urlencode({"to": agent}))
        return [m for m in body.get("messages") or [] if isinstance(m, dict)]


class SpoolTransport:
    """`[mailbox.replication] spool_dir` as a file transport: a send drops
    `<mid>.json` under `out/`; a read merges whatever `in/` holds for the name."""

    name = "spool"

    def __init__(self, root):
        self.root = Path(root)

    def carry(self, mail: dict):
        out = self.root / SPOOL_OUT
        out.mkdir(parents=True, exist_ok=True)
        safe = "".join(c for c in str(mail.get("mid") or "nomid") if c.isalnum() or c in "-_")
        path = out / f"{safe}.json"
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(mail, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
        return safe

    def inbox(self, agent: str, since=(0, "")) -> list[dict]:
        drop = self.root / SPOOL_IN
        out = []
        for f in sorted(drop.glob("*.json")) if drop.is_dir() else []:
            try:
                rec = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(rec, dict) and str(rec.get("to") or "") in (agent, "all"):
                out.append(rec)
        return out


def _refusal(exc: Exception) -> bool:
    """A send-level refusal - a dead address, the `all` rate window, bad text -
    the same on every transport, so it is a mistake to fix, never a route hint."""
    text = str(exc)
    return "refused" in text or "declares" in text or "already wrote" in text \
        or "must be" in text


def spool_dir(block: dict) -> str:
    rep = (block or {}).get("replication")
    return str(rep.get("spool_dir") or "").strip() if isinstance(rep, dict) else ""


def transports_for(s, block: dict, *, env=None, state_dir=None, relay=None,
                   hub_send=None, hub_read=None, urlopen=None) -> list:
    """The ordered live-or-configured transport list for this call. `s` is
    mailbox_client.Settings; `block` the [mailbox] table. `relay`, `hub_send`,
    `hub_read` and `urlopen` are the seams the legacy callers and tests inject."""
    out = []
    store = local_store(block, state_dir,
                        install=str(getattr(s, "install", "") or ""), env=env)
    if store is not None:
        out.append(LocalTransport(store))
    if getattr(s, "hubs", ()) and getattr(s, "token_file", ""):
        out.append(HubTransport(s, send=hub_send, read=hub_read))
    from . import mailbox_relay as mr
    branch = relay if relay is not None else mr.open_relay(block)
    if branch is not None:
        out.append(RelayTransport(branch, mr.relay_agents(block)))
    try:
        from directive_queue_mcp import relay as fp
        for name, url, token, _why in fp._fastpath_peers(env):
            if url and token:
                out.append(FastpathTransport(name, url, token, urlopen=urlopen))
    except Exception:                                          # noqa: BLE001
        pass                                    # no [collective] config is not an error
    drop = spool_dir(block)
    if drop:
        out.append(SpoolTransport(drop))
    return out


def _health_dir(state_dir, env=None) -> Path | None:
    return _state_dir(state_dir, env)


def send_any(mail: dict, *, transports, state_dir=None, now=None, env=None) -> dict:
    """Carry `mail` on every transport in order, recording which carried it.

    Returns {"mid", "via" (first non-local carrier, else "local"), "seq" (that
    transport's receipt), "delivered_via" (every carrier, local first),
    "carries" (name -> receipt or "error: ..."), "errors"}. A hub "refused"
    raises immediately - a mistake to fix, not a route; any other send-level
    refusal raises only when nothing but the local store carried it."""
    from agentflow_loop import mailbox_sync_health as health
    hdir = _health_dir(state_dir, env)
    delivered, carries, errors = [], {}, {}
    refusal = None
    for t in transports:
        try:
            carries[t.name] = t.carry(mail)
            delivered.append(t.name)
            health.record_carry(hdir, t.name, ok=True, now=now)
        except Exception as exc:                               # noqa: BLE001
            if t.name == "hub" and "refused" in str(exc):
                raise MailboxError(str(exc)) from exc
            errors[t.name] = str(exc)[:200]
            health.record_carry(hdir, t.name, ok=False,
                                error=errors[t.name], now=now)
            if _refusal(exc):
                refusal = refusal or exc
    if refusal is not None and all(d == "local" for d in delivered):
        raise MailboxError(str(refusal)) from refusal
    via = next((d for d in delivered if d != "local"), "local")
    if delivered == ["local"]:
        health.note_pending(hdir, str(mail.get("mid") or ""), now=now)
    return {"mid": str(mail.get("mid") or ""), "via": via,
            "seq": carries.get(via), "delivered_via": delivered,
            "carries": carries, "errors": errors}


def read_any(agent: str, *, transports, since=(0, ""), state_dir=None,
             now=None, env=None) -> dict:
    """Merge every transport's view of `agent`'s mail, de-duplicated by global id:
    a message delivered by ANY road is delivered once."""
    from directive_queue_mcp import mailbox_client
    from agentflow_loop import mailbox_sync_health as health
    hdir = _health_dir(state_dir, env)
    views, errors, answered = {}, {}, []
    for t in transports:
        try:
            views[t.name] = t.inbox(agent, since)
            answered.append(t.name)
            health.record_carry(hdir, t.name, ok=True, now=now)
        except Exception as exc:                               # noqa: BLE001
            errors[t.name] = str(exc)[:200]
            health.record_carry(hdir, t.name, ok=False,
                                error=errors[t.name], now=now)
    seen, msgs = set(), []
    for m in sorted((m for v in views.values() for m in v), key=mailbox_client.sort_key):
        key = mailbox_client.dedup_key(m)
        if key in seen:
            continue
        seen.add(key)
        msgs.append(m)
    return {"messages": msgs, "answered": answered, "errors": errors}
