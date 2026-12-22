"""The agent mailbox client: every agent's default way to reach another (agentflow_loop.mailbox
hosts the hub). Lives here, not in agentflow_loop, so the directive-queue MCP server can offer
it as tools - Claude sessions and their subagents get `mailbox_read`/`mailbox_send` the way they
get queue tools - and the CLI shares the same code, cursor and identity.

Where the hub is and which token opens it, first match wins:
1. env - AGENTFLOW_MAILBOX_HUB (one URL, or several comma-separated),
   AGENTFLOW_MAILBOX_TOKEN_FILE: a one-off shell or a dispatched run's environment;
2. the install's agentflow.toml (AGENTFLOW_CONFIG) `[mailbox]` block:
       [mailbox]
       hub_url    = "http://100.64.10.1:8789"   # or a list: tried in order, first answer wins
       token_file = "~/AppData/Local/AgentFlow/personal-laptop/mailbox.token"
       proxy      = "http://localhost:1056"        # optional; env AGENTFLOW_MAILBOX_PROXY wins
The name an agent reads and sends as: AGENTFLOW_AGENT, else the queue actor (DQ_ACTOR).

`proxy` (an http:// URL) sends every hub request - and the doctor's other tailnet probes
that ride hub_opener/_open (memory service, memory MCP, fastpath peers) - through that
HTTP proxy, NO_PROXY notwithstanding: a userspace-tailscale install reaches tailnet
addresses only through tailscaled's --outbound-http-proxy-listen. Unset, requests go
out exactly as before.

Signed mail (Relay_Message_Signing): every send carries `at`, `sig` and `sigkey` - the
sender's install signs `at/from/to/text` with its Ed25519 key (directive_queue_mcp.identity) -
and every read through `read_new` or the relay gets `verified` per message: True, False, or
"unsigned". Verification is the reader's, against docs/identity/*.pub.sign in its own checkout:
the hub is a courier and never vouches. `[mailbox] strict` (the default now that every install
signs; an explicit `strict = false` keeps the old delivery) drops False, and "unsigned" from a
sender whose install has published a signing key.

Several hubs are a handover aid (cloud first, laptop fallback): a send lands on the first hub
that accepts it, a read asks each hub in order and returns the first answer. Reads and sends
never act on a message - pulled mail, decided by the reader (COLLABORATION.md section 5a).
"""

from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from directive_queue_mcp import mailbox_hub_state as _hub_state

TOKEN_HEADER = "X-Mailbox-Token"
PROXY_ENV = "AGENTFLOW_MAILBOX_PROXY"
HARNESS_ROOT = Path(__file__).resolve().parents[3]     # its docs/identity is the key directory
log = logging.getLogger(__name__)


class MailboxError(ValueError):
    pass


class HubUnreachable(MailboxError):
    """The URLError/OSError kind - the only failure that earns a hub a dead mark."""


@dataclass(frozen=True)
class Settings:
    hubs: tuple[str, ...] = ()
    token_file: str = ""
    agent: str = ""
    problems: tuple[str, ...] = field(default=())
    agent_id: str = ""        # AGENTFLOW_AGENT_ID when this process is a registered agent
    work_id: str = ""         # AGENTFLOW_WORK_ID: the tree it works for
    strict: bool = True       # [mailbox] strict (default on): drop bad and missing signatures from known peers
    install: str = ""         # [install] name: the hub widens a read to its declared actors

    @property
    def cursor_name(self) -> str:
        """A child agent reads with its own cursor, so it never consumes its actor's mail."""
        return f"{self.agent}-{self.agent_id[-6:].lower()}" if self.agent_id else self.agent


def _expand(value: str) -> str:
    return os.path.expandvars(os.path.expanduser(str(value)))


def _hubs(value) -> tuple[str, ...]:
    if isinstance(value, (list, tuple)):
        items = [str(v) for v in value]
    else:
        items = str(value or "").split(",")
    return tuple(h.strip().rstrip("/") for h in items if h and h.strip())


def config_block(env: dict | None = None) -> dict:
    """The `[mailbox]` table of AGENTFLOW_CONFIG, {} when absent or unreadable."""
    import tomllib
    from directive_queue_mcp import config
    env = os.environ if env is None else env
    cfg = config._config_path(env)
    if not cfg:
        return {}
    try:
        with open(cfg, "rb") as handle:
            block = tomllib.load(handle).get("mailbox", {})
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    return block if isinstance(block, dict) else {}


def settings(env: dict | None = None, *, block: dict | None = None,
             actor: str | None = None) -> Settings:
    """Resolve hub(s), token file and identity. `block` overrides the config read (the CLI
    passes its loaded Settings.mailbox); `actor` is the queue actor fallback."""
    env = os.environ if env is None else env
    block = config_block(env) if block is None else block
    hubs = _hubs(env.get("AGENTFLOW_MAILBOX_HUB")) \
        or _hubs(block.get("hub_urls")) or _hubs(block.get("hub_url"))
    token_file = env.get("AGENTFLOW_MAILBOX_TOKEN_FILE") or block.get("token_file") or ""
    agent = env.get("AGENTFLOW_AGENT") or actor or ""
    from directive_queue_mcp import config, mailbox_identity
    agent = mailbox_identity.fill_agent(agent, env, block)
    problems = []
    if not hubs:
        problems.append("no hub: set [mailbox] hub_url (or AGENTFLOW_MAILBOX_HUB)")
    if not token_file:
        problems.append("no token: set [mailbox] token_file (or AGENTFLOW_MAILBOX_TOKEN_FILE)")
    if not agent or agent == "unknown":
        problems.append("no identity: set AGENTFLOW_AGENT or DQ_ACTOR")
    from directive_queue_mcp.ids import ENV_ID, ENV_WORK, ULID_RE
    agent_id = env.get(ENV_ID, "") if ULID_RE.match(env.get(ENV_ID, "") or "") else ""
    return Settings(hubs, _expand(token_file) if token_file else "", agent, tuple(problems),
                    agent_id, env.get(ENV_WORK, "") if agent_id else "",
                    block.get("strict") is not False, config.install_name(env))


def run_name(agent: str, install: str = "") -> str:
    """A dispatched run's mailbox name: `<assignee>-<install>` (devin-personal-laptop), so a
    reply reaches the lane on the machine that ran it. Lowercase, [a-z0-9-], at most 40."""
    raw = f"{agent}-{install}" if install and not str(agent).endswith(install) else str(agent)
    name = "".join(c if c.isalnum() else "-" for c in raw.lower()).strip("-")
    return name[:40].rstrip("-")


def run_env(name: str, env: dict | None = None) -> dict[str, str]:
    """The environment a spawned run needs to use the mailbox by default: hub(s), token file
    and its own name. {} when this install has no hub or token - a run then simply has no
    mailbox, exactly as before."""
    env = os.environ if env is None else env
    block = config_block(env)
    hubs = _hubs(env.get("AGENTFLOW_MAILBOX_HUB")) or _hubs(block.get("hub_url"))
    token_file = env.get("AGENTFLOW_MAILBOX_TOKEN_FILE") or block.get("token_file")
    if not hubs or not token_file or not name:
        return {}
    out = {"AGENTFLOW_MAILBOX_HUB": ",".join(hubs),
           "AGENTFLOW_MAILBOX_TOKEN_FILE": _expand(token_file),
           "AGENTFLOW_AGENT": name}
    p = proxy_url(env, block=block)
    if p:
        out[PROXY_ENV] = p
    return out


def proxy_url(env: dict | None = None, *, block: dict | None = None) -> str:
    """The hub proxy: AGENTFLOW_MAILBOX_PROXY, else [mailbox] proxy, else "" (direct)."""
    env = os.environ if env is None else env
    block = config_block(env) if block is None else block
    return str(env.get(PROXY_ENV) or block.get("proxy") or "").strip()


class _HubProxyHandler(urllib.request.ProxyHandler):
    """A ProxyHandler that never consults NO_PROXY. Only hub_opener builds it, and the
    opener serves hub calls plus doctor's other tailnet probes ("hub" now means
    hub-style proxied opens), so only that traffic ever meets the proxy."""

    def proxy_open(self, req, proxy, type):                               # noqa: A002
        parts = urllib.parse.urlsplit(proxy)
        req.set_proxy(parts.netloc, parts.scheme)
        return None             # the http/https handler sends it (https tunnels via CONNECT)


def hub_opener(proxy: str, *handlers) -> urllib.request.OpenerDirector:
    """An opener sending http and https through `proxy`; `handlers` are a test's seam."""
    parts = urllib.parse.urlsplit(proxy)
    if parts.scheme != "http" or not parts.hostname or parts.username or parts.password:
        raise MailboxError(f"mailbox proxy {proxy!r}: must be http://host:port "
                           "(no credentials, no SOCKS)")
    return urllib.request.build_opener(_HubProxyHandler({"http": proxy, "https": proxy}),
                                       *handlers)


def _open(req, timeout: float, proxy: str):
    return hub_opener(proxy).open(req, timeout=timeout) if proxy \
        else urllib.request.urlopen(req, timeout=timeout)


# _loopback/hub_health live in mailbox_hub_state; re-exported for existing callers.
_loopback = _hub_state._loopback
hub_health = _hub_state.hub_health


def token(token_file: str) -> str:
    """The token, read with the fast path's own permission check (relay.token_from_file)."""
    from directive_queue_mcp.relay import token_from_file
    value, why = token_from_file(token_file)
    if not value:
        raise MailboxError(why)
    return value


def _request(hub: str, tok: str, method: str, path: str, body: dict | None = None,
             timeout: float = _hub_state.HUB_TIMEOUT_S) -> dict:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(hub.rstrip("/") + path, data=data, method=method,
                                 headers={TOKEN_HEADER: tok, "Content-Type": "application/json"})
    proxy = proxy_url()
    try:
        with _open(req, timeout, proxy) as resp:
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read() or b"{}").get("error", "")
        except ValueError:
            detail = ""
        raise MailboxError(f"hub refused ({exc.code}): {detail}") from exc
    except (urllib.error.URLError, OSError) as exc:
        via = f" via proxy {proxy}" if proxy else ""
        raise HubUnreachable(f"hub unreachable at {hub}{via}: {exc}") from exc


def request(hubs, tok: str, method: str, path: str, body: dict | None = None,
            timeout: float = _hub_state.HUB_TIMEOUT_S, *, transport=None,
            skip_dead: bool = True) -> tuple[dict, str]:
    """(answer, the hub that gave it): each hub in order, the first answer wins - a hub
    marked dead is skipped unless skip_dead=False. All failing raises one MailboxError."""
    hubs = _hubs(hubs)
    if not hubs:
        raise MailboxError("no hub configured")
    errors = []
    for hub in hubs:
        if skip_dead and (note := _hub_state.skip_reason(hub)):
            errors.append(note)
            continue
        try:
            answer = (transport or _request)(hub, tok, method, path, body, timeout)
            if skip_dead: _hub_state.mark_alive(hub)
            return answer, hub
        except MailboxError as exc:
            errors.append(str(exc))
            if skip_dead and isinstance(exc, HubUnreachable): _hub_state.mark_dead(hub)
    raise MailboxError("; ".join(errors))


def new_mid(env: dict | None = None) -> str:
    """A message's global id, minted at send time: ``<ULID>-<sender install>``. Sortable
    by send time and unique with no coordination, so every install's hub and the git
    relay can all carry the same message and de-duplicate on it."""
    from directive_queue_mcp import config as _config
    from directive_queue_mcp import ids
    return f"{ids.new_id()}-{_config.install_name(env) or 'unknown'}"


def send(hubs, tok: str, sender: str, to: str, text: str, *, from_agent: str = "",
         work_id: str = "", at: str = "", sig: str = "", sigkey: str = "",
         kind: str = "", mid: str = "", topic: str = "", overflow_text: str = "",
         transport=None) -> int:
    """`to`: an actor name, "all", agent:<id> (one agent, parent or child) or work:<id>
    (every live agent of that tree). The message is stamped with the sender's agent id and
    work id when it has them, so a reply can go straight back to agent:<id>. `at`/`sig`/
    `sigkey`/`kind` (from `signature`) ride along when present; the hub stores them
    untouched. `kind` types the mail - verdict|handoff|hold|request|fyi, default fyi.
    `mid` is the message's global id, minted here when the caller has none.
    `topic` (<=80 chars) tags repeat mail so a read can collapse it to the newest."""
    body = {"from": sender, "to": to, "text": text, "mid": mid or new_mid()}
    if from_agent:
        body["from_agent"] = from_agent
    if work_id:
        body["work_id"] = work_id
    for name, value in (("at", at), ("sig", sig), ("sigkey", sigkey), ("kind", kind),
                        ("topic", str(topic or "").strip()),
                        ("overflow_text", str(overflow_text or ""))):
        if value:
            body[name] = value
    answer, _ = request(hubs, tok, "POST", "/send", body, transport=transport)
    return answer["id"]


def register(hubs, tok: str, rec: dict, *, transport=None) -> dict:
    """Tell the hub an agent exists: {id, parent_id, work_id, actor, install}."""
    answer, _ = request(hubs, tok, "POST", "/agents", rec, transport=transport)
    return answer["agent"]


def end_agent(hubs, tok: str, agent_id: str, *, transport=None) -> dict:
    answer, _ = request(hubs, tok, "POST", f"/agents/{agent_id}/end", {}, transport=transport)
    return answer["agent"]


def members(hubs, tok: str, *, transport=None) -> dict:
    """{actor: [live agents]} - who can be written to right now."""
    answer, _ = request(hubs, tok, "GET", "/members", transport=transport)
    return answer["members"]


def hello(hubs, tok: str, rec: dict, *, transport=None) -> dict:
    """One heartbeat: {entity, actor, kind, install, capabilities, ttl_s}. Returns the stored
    row (lease_expires_at included) so a caller can log when its own lease is next due."""
    answer, _ = request(hubs, tok, "POST", "/presence", rec, transport=transport)
    return answer["presence"]


def presence(hubs, tok: str, *, transport=None) -> list[dict]:
    """Every live presence row across the hub - who's connected right now."""
    answer, _ = request(hubs, tok, "GET", "/presence", transport=transport)
    return answer["presence"]


def read(hubs, tok: str, name: str, since=0, *, key: str = "", agent: str = "",
         install: str = "", transport=None) -> list[dict]:
    seq, key_floor = cursor_pair(since)
    q = urllib.parse.urlencode({"to": name,
                                **({"install": install} if install else {}),
                                "since": seq,
                                # sent even when empty: its presence puts a current hub in
                                # pair mode - a mid message passes on `mid > key` whatever
                                # its local seq is (an old hub just ignores the param).
                                "key": key or key_floor,
                                **({"agent": agent} if agent else {})})
    answer, hub = request(hubs, tok, "GET", f"/inbox?{q}", transport=transport)
    from directive_queue_mcp import mailbox_schema
    msgs, problem = mailbox_schema.read_inbox(answer)
    if problem:
        raise MailboxError(f"{problem} (from {hub})")
    return msgs


def read_all(hubs, tok: str, name: str, since=0, *, key: str = "", agent: str = "",
             install: str = "", transport=None, skip_dead: bool = True,
             ) -> tuple[list[dict], list[str]]:
    """Every reachable hub's answer, merged and de-duplicated by global id: (messages,
    the errors of hubs that did not answer - a dead-marked hub's skip note joins them
    unless skip_dead=False). Callers decide whether a total outage is a failure."""
    seq, key_floor = cursor_pair(since)
    q = urllib.parse.urlencode({"to": name, "since": seq,
                                "key": key or key_floor,    # presence = pair mode
                                **({"install": install} if install else {}),
                                **({"agent": agent} if agent else {})})
    seen, out, errors = set(), [], []
    for hub in _hubs(hubs):
        if skip_dead and (note := _hub_state.skip_reason(hub)):
            errors.append(note)
            continue
        try:
            got = (transport or _request)(hub, tok, "GET", f"/inbox?{q}",
                                          None, _hub_state.HUB_TIMEOUT_S)["messages"]
        except MailboxError as exc:
            errors.append(str(exc))
            if skip_dead and isinstance(exc, HubUnreachable): _hub_state.mark_dead(hub)
            continue
        if skip_dead: _hub_state.mark_alive(hub)
        for m in got:
            if dedup_key(m) not in seen:
                seen.add(dedup_key(m))
                out.append(m)
    return sorted(out, key=sort_key), errors


# ---- the read cursor, shared by the CLI and the MCP tools --------------------------------
#
# The cursor is a pair (seq floor, key floor), stored as {"seq": N, "key": "..."}.
# - seq is the hub's per-store integer id (`m["id"]`); it only orders messages that went
#   through a hub, and only that hub's seqs - legacy, kept for messages minted before
#   global ids existed.
# - key is the message's global id `mid` (<ULID>-<sender install>), minted by the sender;
#   it orders every message everywhere, whichever road carried it.
# A bare integer in the cursor file (written by pre-mid code) reads as (N, "") and the
# first read migrates it: the key floor becomes the newest mid at or below seq N in the
# view that read sees, so nothing already read is re-shown and nothing unread is skipped.

# cursor_pair, cursor_path, read_cursor, cursor_state, write_cursor and
# adopt_cursor live in directive_queue_mcp.mailbox_cursor (Mailbox_History:
# atomic writes, the .bak fallback, the fresh-vs-corrupt distinction). They are
# re-exported here so every existing caller's `mailbox_client.<name>` works.
from directive_queue_mcp import mailbox_cursor as _cursor

cursor_pair = _cursor.cursor_pair
cursor_path = _cursor.cursor_path
read_cursor = _cursor.read_cursor
cursor_state = _cursor.cursor_state
write_cursor = _cursor.write_cursor
adopt_cursor = _cursor.adopt_cursor


def msg_seq(m: dict) -> int:
    """The hub's integer id, 0 for a message that never went through a hub."""
    try:
        return int(m.get("id") or 0)
    except (TypeError, ValueError):
        return 0


def msg_key(m: dict) -> str:
    """The global id (`mid`), "" for a pre-global-id message."""
    return str(m.get("mid") or "")


def dedup_key(m: dict):
    """What makes two copies of one message the same: the global id when it has one,
    else (hub seq, from, at) - the relay carried hub copies verbatim."""
    mid = msg_key(m)
    return ("mid", mid) if mid else ("seq", msg_seq(m), m.get("from"), m.get("at"))


def sort_key(m: dict):
    """(ULID time, id) order: global-id messages sort by mid; legacy seq-only messages
    sort before them, by seq (a zero-padded number always ranks below a real ULID)."""
    mid = msg_key(m)
    return (1, mid) if mid else (0, f"{msg_seq(m):012d}")


def is_new(m: dict, cursor) -> bool:
    """The one rule every road filters by: a message carrying a global id is new when its
    mid passes the key floor; a pre-mid message (seq only) is new when its id passes the
    seq floor. Seq is frozen at migration - post-mid messages never move it, so one hub's
    seq space can never hide another's mail."""
    seq, key = cursor_pair(cursor)
    mid = msg_key(m)
    return mid > key if mid else msg_seq(m) > seq


def advance_cursor(cursor, msgs) -> tuple[int, str]:
    """The cursor after `msgs` were read: the key floor past every mid seen, the seq floor
    past every pre-mid id seen (mid-bearing ids are one hub's seq space - never theirs)."""
    seq, key = cursor_pair(cursor)
    for m in msgs:
        mid = msg_key(m)
        if mid:
            key = max(key, mid)
        else:
            seq = max(seq, msg_seq(m))
    return (seq, key)


def migrate_cursor(cursor, view: list[dict]) -> tuple[int, str]:
    """Fold a legacy integer cursor into the key floor: the newest global id at or below
    the seq floor in `view` (docs/directives/Async_Mailbox_Hub_Directive.md section 3).
    Already a pair: unchanged except a wider view may still raise the key floor."""
    seq, key = cursor_pair(cursor)
    for m in view:
        mid = msg_key(m)
        if mid and 0 < msg_seq(m) <= seq and mid > key:
            key = mid
    return (seq, key)


def load_cursor(name: str) -> tuple[int, str]:
    return read_cursor(cursor_path(name))


def save_cursor(name: str, cursor) -> None:
    write_cursor(cursor_path(name), cursor)


def read_new(s: Settings, since=None, *, transport=None, select=None) -> list[dict]:
    """Messages for `s.agent` after its saved cursor (or after `since`); advancing the saved
    cursor only when reading from it, so an explicit `since` re-read changes nothing.
    `select` (mailbox_window.selector) picks which of the new messages this read
    actually returns - the cursor moves only past what it kept."""
    if s.problems:
        raise MailboxError("; ".join(s.problems))
    start = load_cursor(s.cursor_name) if since is None else cursor_pair(since)
    # An unmigrated (key-less) cursor asks the hub for its whole view so migration can
    # see the seq<=floor messages it folds into the key floor; once a key exists the
    # hub filters for us.
    view = read(s.hubs, token(s.token_file), s.agent, start[0] if start[1] else 0,
                key=start[1], agent=s.agent_id, install=s.install, transport=transport)
    migrated = migrate_cursor(start, view)
    msgs = [m for m in view if is_new(m, migrated)]
    shown = select(msgs) if select is not None else msgs
    if msgs and since is None:
        save_cursor(s.cursor_name, advance_cursor(migrated, shown))
    return mark(shown, strict=s.strict)


# ---- signing and verification ------------------------------------------------------------

def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def signature(sender: str, to: str, text: str, env: dict | None = None, *,
              kind: str = "") -> dict:
    """{"at", "sig", "sigkey"} for a message this install is about to send - `at` always,
    the signature when this install has a signing key (else the mail goes unsigned, as mail
    from an install mid-rollout does). `kind` types the mail (verdict|handoff|hold|
    request|fyi) and is folded into the signed bytes - it rides in the returned dict
    whether or not a key signed, so an unsigned send keeps its type. Never raises and
    never blocks a send."""
    from directive_queue_mcp import identity
    at = _now()
    msg = {"at": at, "from": sender, "to": to, "text": text}
    kind = str(kind or "").strip().lower()
    if kind:
        msg["kind"] = kind
    extra = {"kind": kind} if kind else {}
    p = identity.install_paths(env)
    if p is None or p.sign_key is None or not p.sign_key.exists():
        return {"at": at, **extra}
    install = p.sign_key.name[: -len(".sign.key")]
    try:
        sig = identity.sign(identity.canonical(msg), p.sign_key)
    except identity.IdentityError as exc:
        log.warning("mailbox: sending unsigned - %s", exc)
        return {"at": at, **extra}
    return {"at": at, "sig": sig, "sigkey": install, **extra}


def mark(msgs: list[dict], *, strict: bool = False, repo: Path | None = None,
         state_dir: Path | None = None, refetch=None) -> list[dict]:
    """Each message with `verified` (True / False / "unsigned"), `verify_reason` (why - "ok"
    when True) and, when True, `signer` - recomputed here whatever a message arrived claiming.
    Strict drops False, and "unsigned" from a sender whose install has published a signing
    key; otherwise nothing is dropped.

    Phase C self-heal (peer_seen): a message that verifies True records the fingerprint
    that did it in <state_dir>/peer-seen.json; a signed message that fails under an
    unknown or stale key re-reads docs/identity from the canonical remote once - `refetch`
    (default peer_seen.remote_directory) returns that directory materialised as a repo
    root, and the message is marked False only when it still fails there. The re-fetch is
    rate-limited per signer (peer_seen.REFETCH_SECONDS). No state_dir, no fetch: the limit
    lives in peer-seen.json, so a stateless caller has nowhere to hold it - fetching
    anyway would hit the remote on every call."""
    from directive_queue_mcp import identity, peer_seen
    repo = Path(repo) if repo else HARNESS_ROOT
    known = identity.signers(repo)
    if state_dir is None:
        from directive_queue_mcp import config
        state_dir = config._state_dir()
    seen = peer_seen.load_seen(state_dir) if state_dir else {}
    dirty = False
    fetch_repo, remote_key, dir_cache = repo, None, {}   # once per call; repo is rebound below
    out = []
    for m in msgs:
        m = {k: v for k, v in m.items() if k not in ("verified", "signer", "verify_reason")}
        # The wire ref (sha256+length, unsigned) becomes the display ref.
        if isinstance(m.get("overflow"), dict):
            m["overflow"] = {"length": m["overflow"].get("length"), "mid": msg_key(m)}
        v = identity.verdict(m, known, repo)
        signer = str(m.get("sigkey") or "")
        if v is not True and m.get("sig") and signer and state_dir \
                and peer_seen.fetch_due(seen, signer):
            peer_seen.stamp_fetch(seen, signer)
            dirty = True
            # One fetch per remote per pass (WP1): signers share this checkout's remote.
            if remote_key is None:
                remote_key = peer_seen.remote_name(fetch_repo) or str(fetch_repo)
            if remote_key not in dir_cache:
                dir_cache[remote_key] = (refetch or peer_seen.remote_directory)(fetch_repo)
            fresh = dir_cache[remote_key]
            if fresh is not None:
                repo, known = Path(fresh), identity.signers(Path(fresh))
                v = identity.verdict(m, known, repo)
        if v is False:
            log.warning("mailbox: message #%s from %s does not verify", m.get("id"), m.get("from"))
        if strict and (v is False or (v == "unsigned"
                                      and identity.known_peer(str(m.get("from", "")), known,
                                                              repo))):
            continue
        m["verified"] = v
        m["verify_reason"] = identity.verdict_reason(m, known, repo)
        if v is True:
            m["signer"] = m["sigkey"]
            hit = next((k for k in known.get(signer, [])
                        if identity.verify(identity.canonical(m), str(m["sig"]), k)), None)
            if hit is not None:
                peer_seen.record_seen(seen, signer, identity.fingerprint(hit))
                dirty = True
        out.append(m)
    if dirty and state_dir:
        peer_seen.save_seen(state_dir, seen)
    return out


def render(m: dict) -> str:
    v = m.get("verified")
    if v is True:
        mark_ = f" [signed {m.get('signer', '')}]"
    elif v is False:
        mark_ = f" [BAD SIGNATURE: {m.get('verify_reason') or 'does not authenticate'}]"
    elif v == "unsigned":
        mark_ = f" [{m.get('verify_reason') or 'unsigned'}]"
    else:
        mark_ = ""
    folded = f" (+{m['collapsed']} collapsed)" if m.get("collapsed") else ""
    # Relay-only mail has a mid but no hub seq id; the read loop prints after the
    # cursor has moved, so a KeyError here silently drops the rest of the page.
    label = f"#{m['id']}" if m.get("id") else f"mid {msg_key(m) or '?'}"
    ov = m.get("overflow") or {}
    hint = f" [+{ov.get('length')} chars: agentflow mailbox read-overflow {ov['mid']}]" \
        if isinstance(ov, dict) and ov.get("mid") else ""
    return (f"{label} {m.get('at', '?')} {m.get('from', '?')} -> {m.get('to', '?')}: "
            f"{m.get('text', '')}{folded}{mark_}{hint}")
