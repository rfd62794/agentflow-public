"""The mailbox's HTTP half: the hub server, its request handler, and health helpers.

Split out of mailbox.py when the hub module crossed the architecture ratchet's
600-line cap a second time - the Store, the addressing rules and check_bind stay in
mailbox.py; the network surface lives here. The old names (`mailbox.serve`,
`mailbox.health`, `mailbox.make_handler`, ...) keep working through the lazy re-export
at the bottom of mailbox.py, so existing callers and tests are unchanged.
"""

from __future__ import annotations

import errno
import hmac
import json
import subprocess
import sys
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from directive_queue_mcp import mailbox_client                # HARNESS_ROOT at call time
from directive_queue_mcp import mailbox_schema                # /send body + stored-message shape
from directive_queue_mcp.mailbox_client import TOKEN_HEADER   # one header, client and hub

from agentflow_loop import mailbox, mailbox_lock, mailbox_overflow
from agentflow_loop.mailbox import (DEFAULT_PORT, MailboxError, Store,
                                    TooLarge, _NAME_RE, _now, check_bind, client_at)


def _repo_head() -> str | None:
    """`git rev-parse HEAD` of the checkout this module lives in - the same read
    the queue server's whoami reports as code_commit. None outside a worktree."""
    try:
        r = subprocess.run(["git", "-C", str(Path(__file__).resolve().parent),
                            "rev-parse", "HEAD"], capture_output=True, text=True,
                           timeout=15, stdin=subprocess.DEVNULL,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return None
    head = r.stdout.strip()
    return head if r.returncode == 0 and head else None


def _mcp_listener() -> dict:
    """mailbox_mcp's listener status - up/down plus its last _say line - when that
    thread runs in this process; down/blank when it never started (bare serve)."""
    try:
        from agentflow_loop import mailbox_mcp
        return mailbox_mcp.listener_status()
    except Exception:                                                    # noqa: BLE001
        return {"state": "down", "last": ""}


def make_handler(store: Store, token: str, health: dict | None = None, retention=None):
    health = dict(health or {})

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):          # quiet: the log is the store
            pass

        def _reply(self, code: int, body: dict, headers: dict | None = None):
            data = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            for key, val in (headers or {}).items():
                self.send_header(key, val)
            self.end_headers()
            self.wfile.write(data)

        def _authed(self) -> bool:
            sent = self.headers.get(TOKEN_HEADER, "")
            if not hmac.compare_digest(sent.encode(), token.encode()):
                # Read the unread body first: closing a socket with bytes still in it makes
                # Windows send a reset, and the client sees WinError 10053 instead of the 401.
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = 0
                if 0 < length <= mailbox_overflow.MAX_BODY * 2 + 512:
                    self.rfile.read(length)
                self._reply(401, {"error": "bad or missing token"})
                return False
            health["last_request_at"] = _now()      # wall time of an authed request
            return True

        def do_GET(self):
            url = urllib.parse.urlsplit(self.path)
            if url.path == "/health":
                from datetime import datetime, timezone
                from agentflow_loop import mailbox_stats
                now = datetime.now(timezone.utc)
                msgs = store.messages()
                then = health.get("last_request_at") or health.get("started_at") or _now()
                return self._reply(200, {"ok": True, **health,
                                         "ids_per_min": mailbox_stats.ids_per_min(msgs, now),
                                         "admitted_old": mailbox_stats.admitted_old(msgs, now),
                                         "backlog_by_actor":
                                             mailbox_stats.backlog_by_actor(msgs, now),
                                         "mcp_listener": _mcp_listener(),
                                         "idle_s": max(0, int(mailbox._age_s(then, _now())))})
            if not self._authed():
                return
            if url.path == "/members":
                return self._reply(200, {"members": store.members()})
            if url.path == "/presence":
                return self._reply(200, {"presence": store.presence()})
            if url.path == "/log":
                # The whole store: a replicator on another install publishes what it is
                # missing, and doctor reads lag off it. Mail bodies only cross the same
                # token that reads any inbox.
                return self._reply(200, {"messages": store.messages()})
            if url.path.startswith("/history/"):      # Mailbox_History_Digest
                from agentflow_loop import mailbox_history
                return mailbox_history.reply(self._reply, store, url.path[9:])
            if url.path != "/inbox":
                return self._reply(404, {"error": "unknown path"})
            q = urllib.parse.parse_qs(url.query, keep_blank_values=True)
            name = (q.get("to") or [""])[0]
            agent = (q.get("agent") or [""])[0]
            install = (q.get("install") or [""])[0]
            key = q["key"][0] if "key" in q else None
            try:
                since = int((q.get("since") or ["0"])[0])
            except ValueError:
                return self._reply(400, {"error": "since must be a message id"})
            if not _NAME_RE.match(name):
                return self._reply(400, {"error": "to must be an agent name"})
            if install and not _NAME_RE.match(install):
                return self._reply(400, {"error": "install must be an install name"})
            if agent:
                from directive_queue_mcp.ids import ULID_RE
                if not ULID_RE.match(agent):
                    return self._reply(400, {"error": "agent must be a 26-character agent id"})
            return self._reply(200, {"messages": store.inbox(name, since, agent, install,
                                                            key=key)})

        def _body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length > mailbox_overflow.MAX_BODY * 2 + 512:
                raise TooLarge("message too large")
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise MailboxError("the body must be a JSON object")
            return body

        def do_POST(self):
            if not self._authed():
                return
            path = urllib.parse.urlsplit(self.path).path
            try:
                if path == "/send":
                    body = self._body()
                    problem = mailbox_schema.validate_send(body)
                    if problem:
                        return self._reply(400, {"error": f"send body invalid: {problem}"})
                    msg = store.send(body.get("from"), body.get("to"), body.get("text"),
                                     client_at(body.get("at")),
                                     from_agent=str(body.get("from_agent") or ""),
                                     work_id=str(body.get("work_id") or ""),
                                     sig=str(body.get("sig") or ""),
                                     sigkey=str(body.get("sigkey") or ""),
                                     kind=str(body.get("kind") or ""),
                                     mid=str(body.get("mid") or ""),
                                     topic=str(body.get("topic") or ""),
                                     overflow_text=str(body.get("overflow_text") or ""),
                                     overflow=body.get("overflow"),
                                     repo=mailbox_client.HARNESS_ROOT)
                    from agentflow_loop import mailbox_manager
                    pile = mailbox_manager.backlog(store.path, msg["to"],
                                                   store.messages(), retention)
                    return self._reply(201, {"id": msg["id"], "mid": msg["mid"],
                                             "to": msg["to"],
                                             **({"redirected": msg["redirected"]}
                                                if "redirected" in msg else {}),
                                             **({"forwarded_from": msg["forwarded_from"]}
                                                if "forwarded_from" in msg else {}),
                                             **({"backlog": pile} if pile else {})})
                if path == "/agents":
                    return self._reply(201, {"agent": store.register(self._body())})
                if path == "/presence":
                    return self._reply(201, {"presence": store.upsert_presence(self._body())})
                parts = path.strip("/").split("/")
                if len(parts) == 3 and parts[0] == "agents" and parts[2] == "end":
                    return self._reply(200, {"agent": store.end(parts[1])})
            except MailboxError as exc:
                return self._reply(exc.status, {"error": str(exc)})
            except mailbox_lock.LockTimeout:         # nothing stored; retrying is safe
                return self._reply(503, {"error": "store busy, retry"}, {"Retry-After": "5"})
            except (ValueError, AttributeError) as exc:
                return self._reply(400, {"error": str(exc)})
            return self._reply(404, {"error": "unknown path"})

    return Handler


class _Server(ThreadingHTTPServer):
    # http.server sets SO_REUSEADDR, which on Windows lets a second hub bind the same port
    # and split the mail between two processes. A second start must fail instead.
    allow_reuse_address = False
    daemon_threads = True


# "cannot assign requested address": the bind IP is not on this machine (yet) - after a
# sleep or a reboot the tailnet adapter comes up after the logon task starts the hub.
_NOT_YET = {errno.EADDRNOTAVAIL, 10049}
_IN_USE = {errno.EADDRINUSE, 10048}
WAIT_SECONDS = 300


def serve(store: Store, token: str, host: str = "127.0.0.1", port: int = DEFAULT_PORT, *,
          wait: float = 0, sleep=time.sleep, clock=time.monotonic, log=None, retention=None):
    """The hub's server, bound. When `host` is not on this machine yet (the tailnet IP right
    after a resume) it retries with backoff for up to `wait` seconds instead of exiting; a
    port already in use fails at once - another hub is serving it."""
    check_bind(host)
    if not token:
        raise MailboxError("no token: refusing to serve unauthenticated")
    log = log or (lambda line: print(line, file=sys.stderr))
    deadline, delay = clock() + wait, 2.0
    health = {"code_commit": _repo_head(), "started_at": _now()}
    while True:
        try:
            # mailbox._Server, not this module's: tests monkeypatch mailbox._Server and
            # the lazy re-export at mailbox.py's bottom is where that name resolves.
            return mailbox._Server((host, port), make_handler(store, token, health, retention))
        except OSError as exc:
            if exc.errno in _IN_USE or getattr(exc, "winerror", None) in _IN_USE:
                raise MailboxError(f"{host}:{port} is already in use - another hub is "
                                   "serving it (`agentflow mailbox` clients can use it)") from exc
            not_yet = exc.errno in _NOT_YET or getattr(exc, "winerror", None) in _NOT_YET
            if not not_yet or clock() >= deadline:
                raise MailboxError(f"cannot bind {host}:{port}: {exc}"
                                   + (" - is Tailscale up on this machine?" if not_yet else "")
                                   ) from exc
            log(f"mailbox: {host} is not up yet ({exc.strerror or exc}); retrying in "
                f"{delay:g}s")
            sleep(min(delay, max(0.0, deadline - clock())))
            delay = min(delay * 2, 30.0)


def health(hub: str, timeout: float = 3.0) -> dict:
    """GET <hub>/health (no token needed) -> the parsed payload; {} on any
    failure - a hub that cannot answer reads as 'not up'."""
    import urllib.request
    try:
        with urllib.request.urlopen(hub.rstrip("/") + "/health", timeout=timeout) as resp:
            data = json.loads(resp.read() or b"{}")
    except Exception:                                                    # noqa: BLE001
        return {}
    return data if isinstance(data, dict) else {}


def serve_url(source=None) -> str:
    """The address THIS install's hub serves: [mailbox] serve_bind (else
    127.0.0.1) on `mailbox serve`'s default port - the one the task runs with."""
    env = {"AGENTFLOW_CONFIG": str(source)} if source else None
    bind = mailbox_client.config_block(env).get("serve_bind") or "127.0.0.1"
    return f"http://{bind}:{DEFAULT_PORT}"


def wait_for_commit(hub: str, target: str, read=None, sleep=None,
                    tries: int = 20, gap: float = 3.0) -> str:
    """The code_commit /health reports once it reaches `target`, else the last
    one seen inside the ~tries*gap-second budget ("" when it never answered)."""
    read, sleep = read or health, sleep or time.sleep
    serving = ""
    for _ in range(tries):
        sleep(gap)
        serving = str((read(hub) or {}).get("code_commit") or "")
        if serving == target:
            break
    return serving
