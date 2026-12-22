"""The collective fast plane's client half: reach a peer's collective-serve.

The server side lives in agentflow_loop.collective_serve; this module is the
caller. It sits in the queue package so the `collective_relay` MCP tool, the
chat router's `@install` prefix and `agentflow relay` all share one
implementation. Config is read per call from AGENTFLOW_CONFIG's [collective]
table - the same read pattern as config.delegate_enabled, so a revoked peer or
token stops working on the next call without a server restart:

  peers[] entries carry the endpoint as `fastpath_url` (a full http(s) base URL)
  or `fastpath_ip` + `fastpath_port`; `fastpath_token_file` names the shared
  secret. A peers[] entry may also carry its own `fastpath_token_file` - the
  token that install accepts, used when calling it; absent, the install's own
  token is sent (the original shared-token shape). WireGuard encrypts the
  transport; the token authenticates the caller.

The transport itself is one urllib call behind `urlopen`, so tests never touch
a socket.

Two more verbs share the same peer resolution: `announce` (fire-and-forget
POST /announce of a local event - status_changed, branch_published,
main_advanced - to every fastpath peer) and `peer_views` (GET /head on each
fastpath peer, the approve-time liveness read). Both degrade silently: a peer
without an endpoint or token simply has no view to give.

The pseudo-peer "self" is this install's own endpoint: `peer_spec("self")`,
`probe_status("self")`, `relay("self", ...)` and `claim()` resolve it at call
time - an explicit peers[] entry naming this install wins, else the live
tailnet IP + [collective] fastpath_port. `claim` is the advisory same-install
lease the queue takes before approve/dispatch/mark_done; like every fast-path
call it fails open - unconfigured or unreachable means proceed as before.
"""

from __future__ import annotations

import json
import os
import sys
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

from directive_queue_mcp import config

DEFAULT_PORT = 8788
TIMEOUT_S = 10
# Fire-and-forget announce and the approve-time /head read: short on purpose.
# A slow answer here stalls a queue write; a missed event or absent view is
# exactly what the git-plane fallbacks already cover.
ANNOUNCE_TIMEOUT_S = 4
HEAD_TIMEOUT_S = 4
# `agentflow doctor`'s /status probe. A peer's /status builds its whole collective
# document (git, queue, budget) per call - measured ~3.5s on the laptop 2026-09-23 -
# so the old 5s probe reported a healthy peer as "timed out".
PROBE_TIMEOUT_S = 15
TOKEN_HEADER = "X-Fastpath-Token"


class RelayError(Exception):
    """The peer could not be reached at all - the flag a caller falls back on."""


def _collective(env: dict | None = None) -> dict:
    """The install's [collective] table from AGENTFLOW_CONFIG; {} when unreadable."""
    env = os.environ if env is None else env
    cfg = config._config_path(env)
    if cfg:
        try:
            with open(cfg, "rb") as handle:
                coll = tomllib.load(handle).get("collective", {})
            return coll if isinstance(coll, dict) else {}
        except (OSError, tomllib.TOMLDecodeError):
            pass
    return {}


def _peers(env: dict | None = None) -> list[dict]:
    peers = _collective(env).get("peers")
    return [s for s in peers or [] if isinstance(s, dict)]


def _install_name(env: dict | None = None) -> str:
    """This install's [install].name from the same config file; "" unreadable.
    Thin wrapper over config.install_name - the same read, the same failure
    modes, one _config_path() default behind both."""
    return str(config.install_name(env) or "")


def _log_stderr(line: str) -> None:
    print(f"fastpath: {line}", file=sys.stderr)


def _fastpath_peers(env: dict | None = None) -> list[tuple[str, str, str | None, str]]:
    """(install, url, token-or-None, why) for each peer with a fastpath endpoint.

    This install's own peers[] entry (configs list every member, including
    self) is skipped - self-announcing would write our own events into our own
    log and self-viewing would make the approve check argue with itself.
    """
    conf = _collective(env)
    me = _install_name(env).lower()
    out = []
    for spec in _peers(env):
        name = str(spec.get("install") or "")
        if not name or (me and name.lower() == me):
            continue
        url = peer_url(spec)
        if not url:
            continue                          # a git-plane-only peer
        token, why = peer_token(spec, conf)
        out.append((name, url, token, why))
    return out


SELF = "self"


def _tailnet_ip():
    """This install's tailnet IPv4, via the loop package's probe - resolved at
    call time like everything else here. None when the loop package or
    tailscale itself is absent: 'self' then resolves to nothing, the same
    fail-open posture as a peer with no endpoint."""
    try:
        from agentflow_loop import collective_serve
        return collective_serve.tailnet_ip()
    except Exception:                                 # noqa: BLE001 - never raise
        return None


def self_url(env: dict | None = None, *, tailnet_ip=None) -> str | None:
    """This install's own fast-path base URL - the 'self' peer.

    A [[collective.peers]] entry naming this install wins (a non-default port
    or a future loopback bind is honored); otherwise the live tailnet IP +
    [collective] fastpath_port (default 8788), no config required. None when
    no tailnet IP resolves."""
    me = _install_name(env)
    if me:
        for spec in _peers(env):
            if str(spec.get("install") or "").lower() == me.lower():
                url = peer_url(spec)
                if url:
                    return url
                break
    try:
        ip = (tailnet_ip or _tailnet_ip)()
    except Exception:                                 # noqa: BLE001 - never raise
        return None
    if not ip:
        return None
    try:
        port = int(_collective(env).get("fastpath_port") or DEFAULT_PORT)
    except (TypeError, ValueError):
        return None
    return f"http://{ip}:{port}"


def _self_spec(env: dict | None = None, *, tailnet_ip=None) -> dict | None:
    """A peers[]-shaped entry for this install itself - the own-token auth
    path needs nothing else."""
    url = self_url(env, tailnet_ip=tailnet_ip)
    if url is None:
        return None
    return {"install": _install_name(env) or SELF, "fastpath_url": url}


def announce(kind: str, payload: dict | None = None, *, env: dict | None = None,
             urlopen=None, timeout: float = ANNOUNCE_TIMEOUT_S,
             log=None, include_self: bool = False) -> dict[str, str]:
    """POST {kind, install, ...payload} to /announce on every fastpath peer.

    Fire-and-forget by contract: returns {install: "ok" | reason}; a missing
    token, an unreachable or refusing peer lands as an entry plus one log
    line each - never an exception, never a retry, never a stall worth
    noticing in a queue write. `include_self` also posts to this install's own
    endpoint (the local /claim emissions) so our own peer-events log shows the
    activity too.
    """
    body = {"kind": str(kind), "install": _install_name(env)}
    body.update(payload or {})
    results: dict[str, str] = {}
    try:
        peers = _fastpath_peers(env)
    except Exception as exc:                          # noqa: BLE001 - never raise
        (log or _log_stderr)(f"announce {kind}: cannot read peers: {exc}")
        return results
    if include_self:
        spec = _self_spec(env)
        if spec is not None:
            token, why = peer_token(spec, _collective(env))
            peers.append((str(spec["install"]), spec["fastpath_url"], token, why))
    for name, url, token, why in peers:
        if token is None:
            results[name] = f"not configured: {why}"
            continue
        try:
            status, resp = request(f"{url}/announce", token, method="POST",
                                   payload=body, timeout=timeout, urlopen=urlopen)
        except RelayError as exc:
            results[name] = f"unreachable: {exc}"
        except Exception as exc:                      # noqa: BLE001 - never raise
            results[name] = f"error: {exc}"
        else:
            results[name] = "ok" if status == 202 else \
                f"HTTP {status}: {resp.get('error') or 'no body'}"
    for name, outcome in results.items():
        if outcome != "ok":
            try:
                (log or _log_stderr)(f"announce {kind} to {name}: {outcome}")
            except Exception:                         # noqa: BLE001 - never raise
                pass
    return results


def peer_views(env: dict | None = None, *, timeout: float = HEAD_TIMEOUT_S,
               urlopen=None) -> tuple[dict[str, dict], list[str]]:
    """({install: /head body}, [install]) across fastpath peers.

    The approve-time liveness read. Peers without an endpoint or token are
    absent from both lists - they had no view to give; peers that erred or
    refused land in the second list so the caller can log one line and proceed
    on the git vote alone (fail-open by design)."""
    views: dict[str, dict] = {}
    down: list[str] = []
    for name, url, token, _why in _fastpath_peers(env):
        if token is None:
            continue
        try:
            status, body = request(f"{url}/head", token, timeout=timeout,
                                   urlopen=urlopen)
        except RelayError:
            down.append(name)
            continue
        if status == 200 and isinstance(body, dict):
            views[name] = body
        else:
            down.append(name)
    return views, down


def peer_names(env: dict | None = None) -> list[str]:
    return [str(s.get("install")) for s in _peers(env) if s.get("install")]


def peer_spec(install: str, env: dict | None = None, *, tailnet_ip=None) -> dict | None:
    """The peers[] entry for `install`: the full name first, then the short alias -
    the last '-' segment (tower-b -> "tower"), the same suffixes
    config.human_actor derives for the install-scoped actor names. The literal
    "self" resolves to this install's own endpoint (self_url), no peers[] entry
    required.
    """
    wanted = str(install or "").strip().lower()
    if wanted == SELF:
        return _self_spec(env, tailnet_ip=tailnet_ip)
    specs = _peers(env)
    for spec in specs:
        if str(spec.get("install") or "").lower() == wanted:
            return spec
    for spec in specs:
        name = str(spec.get("install") or "")
        if name.rsplit("-", 1)[-1].lower() == wanted:
            return spec
    return None


def peer_url(spec: dict) -> str | None:
    """The peer's collective-serve base URL from its peers[] entry, or None when the
    entry carries no fastpath endpoint (a git-plane-only peer). A non-http(s)
    `fastpath_url` reads as absent - the token must never ride an exotic scheme."""
    url = str(spec.get("fastpath_url") or "").strip()
    if url:
        return url.rstrip("/") if url.startswith(("http://", "https://")) else None
    ip = str(spec.get("fastpath_ip") or "").strip()
    if not ip:
        return None
    try:
        port = int(spec.get("fastpath_port") or DEFAULT_PORT)
    except (TypeError, ValueError):
        return None
    return f"http://{ip}:{port}"


def token_from_file(path, *, stat=os.stat) -> tuple[str | None, str]:
    """(token, "") or (None, refusal). A group/world-readable file is refused where
    the platform reports real permission bits; on Windows os.stat carries no ACL
    (the mode is synthesised from the read-only attribute), so the mode check is
    skipped there - the file's ACL is install ops' business, out of code's reach.
    An injected `stat` seam is trusted to report real bits on every platform."""
    p = Path(os.path.expandvars(str(path))).expanduser()
    try:
        st = stat(p)
    except OSError as exc:
        return None, f"token file unreadable: {exc}"
    if (os.name != "nt" or stat is not os.stat) and st.st_mode & 0o077:
        return None, f"token file {p} is group/world-readable"
    try:
        token = p.read_text(encoding="utf-8").strip()
    except OSError as exc:
        return None, f"token file unreadable: {exc}"
    return (token, "") if token else (None, f"token file {p} is empty")


def read_token(env: dict | None = None) -> tuple[str | None, str]:
    """The shared token from [collective] fastpath_token_file, or (None, refusal)."""
    raw = _collective(env).get("fastpath_token_file")
    if not raw:
        return None, "[collective] fastpath_token_file is not set"
    return token_from_file(raw)


def peer_token_file(spec: dict, conf: dict) -> str | None:
    """Which file the token presented to `spec`'s install is read from: the peer
    entry's own `fastpath_token_file` when it carries one, else this install's
    `[collective] fastpath_token_file` (the shared-token fallback)."""
    raw = str(spec.get("fastpath_token_file") or "").strip()
    return raw or conf.get("fastpath_token_file") or None


def peer_token(spec: dict, conf: dict) -> tuple[str | None, str]:
    """The token `spec`'s install accepts, or (None, refusal). Per-peer file when
    the entry sets one, else the install's own token - so a collective that
    still shares one secret keeps working unchanged."""
    raw = peer_token_file(spec, conf)
    if not raw:
        return None, "[collective] fastpath_token_file is not set"
    return token_from_file(raw)


def request(url: str, token: str, *, method: str = "GET", payload: dict | None = None,
            timeout: float = TIMEOUT_S, urlopen=None, proxy: str = "") -> tuple[int, dict]:
    """One HTTP call; (status, body-as-dict). Only a transport failure raises
    RelayError - an HTTP status is an answer from the peer, not a failure.
    The token travels in a header and is never put in a log or an error string.
    `proxy` (a resolved [mailbox] proxy) routes the call through mailbox_client's
    hub opener when the target is not loopback - the only road a userspace-tailscale
    install has to a peer's tailnet address. An injected urlopen still wins."""
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header(TOKEN_HEADER, token)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if urlopen is None and proxy:
        from directive_queue_mcp import mailbox_client
        if not mailbox_client._loopback(url):
            urlopen = mailbox_client.hub_opener(proxy).open
    try:
        with (urlopen or urllib.request.urlopen)(req, timeout=timeout) as resp:
            status, raw = resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        # An HTTPError is also the response object: its body carries the refusal.
        try:
            raw = exc.read().decode("utf-8", errors="replace")
        except Exception:
            raw = ""
        status = exc.code
    except (OSError, ValueError) as exc:
        raise RelayError(str(exc)) from exc
    try:
        body = json.loads(raw) if raw else {}
    except ValueError:
        body = {}
    return status, body if isinstance(body, dict) else {}


def relay(install: str, command: str, *, channel: str, actor: str,
          env: dict | None = None, urlopen=None, timeout: float = TIMEOUT_S) -> dict:
    """POST `command` to the named peer's /command and return its reply.

    {"reply", "who"} on a 200; {"error"} on a configured-but-refused call;
    {"error", "unreachable": True} when the peer could not be reached at all -
    the flag the chat service falls back to the git plane on. The caller's
    channel and actor go in the body unchanged: the relay transports, it never
    re-authors. `install` is this install's own name - the actor binding's
    second factor on the receiving side.
    """
    command = str(command or "").strip()
    if not command:
        return {"error": "command is required"}
    spec = peer_spec(install, env)
    if spec is None:
        known = ", ".join(peer_names(env)) or "none configured"
        return {"error": f"no peer install called {install!r} (peers: {known})"}
    name = str(spec.get("install") or install)
    url = peer_url(spec)
    if not url:
        return {"error": f"peer {name} has no fastpath_url/fastpath_ip in [collective] peers"}
    token, why = peer_token(spec, _collective(env))
    if token is None:
        return {"error": f"fastpath not configured: {why}"}
    try:
        status, body = request(f"{url}/command", token, method="POST",
                               payload={"command": command, "channel": channel,
                                        "actor": actor, "install": _install_name(env)},
                               timeout=timeout, urlopen=urlopen)
    except RelayError as exc:
        return {"error": f"{name} unreachable: {exc}", "unreachable": True}
    if status == 200 and "reply" in body:
        return {"reply": str(body["reply"]), "who": body.get("who") or name}
    return {"error": f"{name} refused ({status}): {body.get('error') or 'no reply'}"}


def probe_status(url: str, token: str | None = None, *, env: dict | None = None,
                 timeout: float = PROBE_TIMEOUT_S, urlopen=None,
                 tailnet_ip=None, proxy: str = "") -> tuple[bool, str]:
    """(ok, detail) for `agentflow doctor`: is a collective-serve base URL answering.
    `url` may be the literal "self" - resolved to this install's own endpoint
    with the install's own token. `proxy` is a resolved [mailbox] proxy; only a
    non-loopback target rides it, and the detail then says "via proxy <p>" the
    way mailbox_client.hub_health's does."""
    if str(url).strip().lower() == SELF:
        resolved = self_url(env, tailnet_ip=tailnet_ip)
        if resolved is None:
            return False, "self: no fastpath endpoint resolves (no tailnet IP?)"
        url = resolved
        if token is None:
            token, why = read_token(env)
            if token is None:
                return False, f"self: {why}"
    use = ""
    if proxy and urlopen is None:
        from directive_queue_mcp import mailbox_client
        use = "" if mailbox_client._loopback(url) else proxy
    via = f" via proxy {use}" if use else ""
    try:
        status, body = request(url.rstrip("/") + "/status", token or "",
                               timeout=timeout, urlopen=urlopen, proxy=use)
    except RelayError as exc:
        return False, f"unreachable{via}: {exc}" if use else str(exc)
    if status == 200:
        return True, f"answering{via} (install {body.get('install') or '?'})"
    return False, f"HTTP {status}{via}: {body.get('error') or 'no body'}"


def claim(key: str, actor: str, *, kind: str = "directive", ttl_s: int | None = None,
          release: bool = False, env: dict | None = None, urlopen=None,
          timeout: float = ANNOUNCE_TIMEOUT_S, tailnet_ip=None) -> dict:
    """POST /claim on this install's own endpoint - the advisory same-install
    lease the queue takes before approve / dispatch / mark_done.

    {"status", "body"} when the endpoint answered: 201 granted, 200 renewed or
    released, 409 held by another actor (body carries holder + age_s).
    {"unreachable": True, "error"} on a transport failure and
    {"unconfigured": True, "error"} when self or the token cannot be resolved -
    both mean "proceed exactly as before", never a new refusal. The token is
    this install's own fastpath_token_file, and the read happens before the
    tailnet probe so a host without fastpath config never runs it."""
    token, why = read_token(env)
    if token is None:
        return {"unconfigured": True, "error": why}
    url = self_url(env, tailnet_ip=tailnet_ip)
    if url is None:
        return {"unconfigured": True,
                "error": "self: no fastpath endpoint resolves (no tailnet IP?)"}
    payload = {"kind": str(kind), "key": str(key), "actor": str(actor)}
    if ttl_s is not None:
        payload["ttl_s"] = ttl_s
    if release:
        payload["release"] = True
    try:
        status, body = request(f"{url}/claim", token, method="POST",
                               payload=payload, timeout=timeout, urlopen=urlopen)
    except Exception as exc:                          # noqa: BLE001 - never raise
        return {"unreachable": True, "error": str(exc)}
    return {"status": status, "body": body}


def claims(env: dict | None = None, *, urlopen=None,
           timeout: float = ANNOUNCE_TIMEOUT_S, tailnet_ip=None) -> dict:
    """GET /claims on this install's own endpoint - a read-only peek at the
    live same-install leases. It takes no lease and renews none, which is the
    difference from claim(): the `queue ready` view must see who holds a row
    without becoming a holder itself (OSS_Queue_Ready_View_And_Atomic_Claim).

    {"claims": [lease, ...]} when the endpoint answered 200; otherwise
    {"unreachable": True, "error"} or {"unconfigured": True, "error"} - both
    mean "no lease is known", never a refusal. Never raises."""
    token, why = read_token(env)
    if token is None:
        return {"unconfigured": True, "error": why}
    url = self_url(env, tailnet_ip=tailnet_ip)
    if url is None:
        return {"unconfigured": True,
                "error": "self: no fastpath endpoint resolves (no tailnet IP?)"}
    try:
        status, body = request(f"{url}/claims", token, timeout=timeout,
                               urlopen=urlopen)
    except Exception as exc:                          # noqa: BLE001 - never raise
        return {"unreachable": True, "error": str(exc)}
    if status != 200 or not isinstance(body.get("claims"), list):
        return {"unreachable": True, "error": f"HTTP {status}"}
    return {"claims": [c for c in body["claims"] if isinstance(c, dict)]}
