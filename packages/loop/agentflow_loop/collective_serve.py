"""`agentflow collective-serve`: the fast plane's mesh endpoint.

One HTTP service bound to this install's tailnet IP only - resolved from
`tailscale ip -4` at startup, never 0.0.0.0 and never localhost-only, so the
port is unreachable from LAN or WAN (docs/superpowers/specs/2026-09-23-collective-fastpath.md):

  GET /status    the live collective.build document, not the last published
                 snapshot; cached in memory for STATUS_CACHE_S so a peer that
                 polls before every approve is not paying for a full build
  GET /head      the cheap frequent-polling view: install, updated_at, head
                 (main sha per workspace repo), live runs, queue_counts, and
                 the last HEAD_EVENTS peer events - no workspace scan, no budget
  POST /command  a chat command run through this install's own router; the reply
                 text is the body. The caller's channel + actor pass through
                 verbatim - the relay transports, it never re-authors - but the
                 body must also name the sending install, and the actor must be
                 one that install speaks for (relay_actor): a human name, a
                 foreign actor, or an approve/done verb is refused, never routed
  POST /announce record one peer event ({kind, install, repo, ...}) in
                 <state_dir>/peer-events.jsonl, bounded to peer_events.KEEP;
                 202 on a known kind, 400 otherwise. Recording is all it does -
                 events are transport, never re-authored queue state
  POST /claim   take or renew the advisory same-install lease {kind, key,
                 actor, ttl_s} - 201 granted, 200 renewed by its holder, 409
                 while another actor holds it; `release: true` (or DELETE
                 /claim) frees it, holder only. Leases live in
                 <state_dir>/claims.json and expire on their own
  GET /claims   the currently-unexpired claims - observability only
  GET /runs     live dispatches (pids, directives, elapsed) from last_runs +
                 pid_alive, scoped like the published document: AgentFlow by
                 name, every other repo a count (C2)

Auth is the shared token from `[collective] fastpath_token_file`, required on
every call: missing or wrong is a 401, and when the key is absent the service
refuses to start rather than run unauthenticated. /status, /head and /runs are
read-only by construction - /command goes through the router so a peer's powers
are exactly what its channel already has, and /announce only appends to the
peer-events log. The client
half (peer config, the token file read, the POST) is directive_queue_mcp.relay.

Every machine touch sits in `seams` - the tailnet probe, the status build, the
run list, the router call - so tests never open a socket or spawn a process.
"""

from __future__ import annotations

import getpass
import hmac
import ipaddress
import json
import os
import secrets
import subprocess
import sys
import time
import urllib.parse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import install_task, leases, peer_events, peer_health
from agentflow_loop import config, relay_actor
from agentflow_loop.config import REPO_ROOT
from directive_queue_mcp import identity, relay as fastpath

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

# /status serves the last build for this long: a peer polls it before every
# approve, and an uncached build measured ~3.7s on the laptop (2026-09-23).
STATUS_CACHE_S = 30
# How many peer-events.jsonl entries /head carries back.
HEAD_EVENTS = 20

# The CGNAT range tailscale assigns. The promise is "tailnet only", so the
# address itself is checked, not the command that produced it.
TAILNET = ipaddress.ip_network("100.64.0.0/10")

# Per-caller auth-failure throttle: AUTH_MAX_FAILURES inside AUTH_WINDOW_S and
# the caller gets 429 for the rest of the window. In memory, per process - that
# is the intended scope.
AUTH_WINDOW_S = 60
AUTH_MAX_FAILURES = 10

# After `fastpath rotate` the old token lives on as <file>.prev and is still
# accepted for this many hours ([collective] fastpath_grace_hours overrides),
# so the peer can receive the new file and repoint without an outage.
GRACE_HOURS = 24.0

# A caller still on the .prev token gets one chat.log line per hour - per
# caller, not per call (a polling peer would otherwise bury the log).
PREV_LOG_S = 3600


def _collective():
    """agentflow_loop.collective, imported on first use: it drags in tick, pulse_steps,
    balance and agentflow_board, which importing this module (and the serve verb's startup)
    does not need until a /status build or a git read."""
    from agentflow_loop import collective
    return collective


def is_tailnet(ip: str) -> bool:
    """True only when `ip` parses and sits inside TAILNET. Anything else - a LAN
    address, garbage, a shadowed `tailscale` binary's output - is False."""
    try:
        return ipaddress.ip_address(ip) in TAILNET
    except ValueError:
        return False


def tailnet_ip(run=subprocess.run) -> str | None:
    """This machine's tailnet IPv4 - the only address the service may bind. None
    when tailscale is missing or answers nothing: the service then refuses to
    start rather than fall back to a wider bind."""
    try:
        r = run(["tailscale", "ip", "-4"], capture_output=True, text=True, timeout=15,
                stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    first = (r.stdout.strip().splitlines() or [""])[0].strip()
    return first or None


def token_state(settings, *, stat=os.stat) -> tuple[str | None, str]:
    """(token, "") or (None, refusal): the [collective] fastpath_token_file, read
    per call so a rotation lands without a restart. The file's mode is checked
    inside token_from_file on platforms whose stat carries real permission bits."""
    conf = getattr(settings, "collective", None) or {}
    raw = conf.get("fastpath_token_file")
    if not raw:
        return None, "[collective] fastpath_token_file is not set"
    return fastpath.token_from_file(raw, stat=stat)


def _token_file(settings) -> Path | None:
    raw = (getattr(settings, "collective", None) or {}).get("fastpath_token_file")
    return Path(os.path.expandvars(str(raw))).expanduser() if raw else None


def _grace_hours(conf: dict) -> float:
    try:
        return float(conf.get("fastpath_grace_hours") or GRACE_HOURS)
    except (TypeError, ValueError):
        return GRACE_HOURS


def _prev_state(settings, *, now: float | None = None,
                stat=os.stat) -> tuple[str, float, float] | None:
    """(token, age_hours, grace_hours) while `<file>.prev` sits inside its grace
    window, else None - prev_token's window rules, plus the numbers the auth log
    line and doctor's grace row need. A bad .prev never takes the live token
    down with it."""
    path = _token_file(settings)
    if path is None:
        return None
    prev = Path(str(path) + ".prev")
    try:
        age = (time.time() if now is None else now) - prev.stat().st_mtime
    except OSError:
        return None
    grace = _grace_hours(getattr(settings, "collective", None) or {})
    if age > grace * 3600:
        return None
    token, _ = fastpath.token_from_file(prev, stat=stat)
    if token is None:
        return None
    return token, age / 3600, grace


def prev_token(settings, *, now: float | None = None, stat=os.stat) -> str | None:
    """The rotated-out token while it is still in its grace window: `<file>.prev`,
    written by `fastpath rotate`, accepted for [collective] fastpath_grace_hours
    (default 24) after its mtime so the peer can switch without an outage. None
    when there is no .prev, it is older than the window, or it is unreadable -
    a bad .prev never takes the live token down with it."""
    state = _prev_state(settings, now=now, stat=stat)
    return state[0] if state else None


def task_registered(name: str, run=subprocess.run) -> bool | None:
    """Is the named scheduled task registered? None when the question cannot be
    asked at all (no schtasks, non-Windows) - an honest unknown, not a pass."""
    if os.name != "nt":
        return None
    try:
        r = run(["schtasks", "/query", "/tn", name], capture_output=True, text=True,
                timeout=15, stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.returncode == 0


def _owner_only(path: Path, run=subprocess.run) -> bool:
    """Restrict a token file to its owner: icacls on Windows (os.stat there
    carries no ACL), chmod 0600 elsewhere. False when the hardening failed."""
    if os.name == "nt":
        try:
            r = run(["icacls", str(path), "/inheritance:r", "/grant:r",
                     f"{getpass.getuser()}:F"], capture_output=True, text=True,
                    timeout=30, stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return r.returncode == 0
    try:
        os.chmod(path, 0o600)
    except OSError:
        return False
    return True


def rotate(settings, *, run=subprocess.run) -> int:
    """`agentflow fastpath rotate`: replace this install's fastpath token.

    Writes a fresh secrets.token_urlsafe(32) to [collective] fastpath_token_file,
    keeps the old value as <file>.prev (still accepted for fastpath_grace_hours,
    so the peer can switch without an outage), locks both owner-only and prints
    the taildrop next step. The token itself is never printed, logged or
    returned."""
    conf = getattr(settings, "collective", None) or {}
    path = _token_file(settings)
    if path is None:
        print("fastpath rotate: [collective] fastpath_token_file is not set", file=sys.stderr)
        return 2
    prev = Path(str(path) + ".prev")
    try:
        old = path.read_text(encoding="utf-8").strip() or None
    except OSError:
        old = None
    if old:
        try:
            prev.write_text(old + "\n", encoding="utf-8")
        except OSError as exc:
            print(f"fastpath rotate: cannot write {prev}: {exc}", file=sys.stderr)
            return 2
        if not _owner_only(prev, run):
            print(f"fastpath rotate: could not lock {prev} owner-only", file=sys.stderr)
            return 2
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(secrets.token_urlsafe(32) + "\n", encoding="utf-8")
    except OSError as exc:
        print(f"fastpath rotate: cannot write {path}: {exc}", file=sys.stderr)
        return 2
    if not _owner_only(path, run):
        print(f"fastpath rotate: wrote {path} but could not lock it owner-only - "
              "fix its ACL before serving", file=sys.stderr)
        return 2
    if old:
        print(f"fastpath rotate: wrote a new token to {path} (owner-only); the previous "
              f"one is {prev} and stays accepted for {_grace_hours(conf):g}h")
    else:
        print(f"fastpath rotate: wrote a new token to {path} (owner-only)")
    hosts = [str(s.get("install")) for s in conf.get("peers") or []
             if isinstance(s, dict) and fastpath.peer_url(s)]
    if hosts:
        print("send it to each peer, then point that peer's peers[] entry for this "
              "install at the file it receives:")
        for host in hosts:
            print(f"  tailscale file cp {path} {host}:")
    else:
        print(f"send it to the peer: tailscale file cp {path} <peer-host>:")
    return 0


def _speaks_for(install: str, actor: str) -> bool:
    """docs/identity/<install>.actors in the committed directory - the mailbox's
    own binding, read per call so a renamed actor stops relaying on the next
    request. A seam input: the directory is a repo read."""
    return identity.speaks_for(install, actor, REPO_ROOT)


def _sign_pub_on_main(install: str) -> bool:
    """Is `install`'s signing pub committed - docs/identity/<install>.pub.sign
    in the checkout the live install serves from (its main)?"""
    return (REPO_ROOT / identity.DIRECTORY
            / f"{install}{identity.SIGN_SUFFIX}").is_file()


def _route(settings, msg):
    """A relayed command through this install's router, under the caller's actor.

    agentflow_chat is imported lazily like cli.py's `chat` verb does: the loop
    package is imported by chat, so the edge only ever runs one way at call time.
    """
    from agentflow_chat import router
    from agentflow_chat.services import AgentFlowServices
    return router.handle(msg, AgentFlowServices(settings, actor=msg.user))


def _last_runs():
    from directive_queue_mcp import runner
    return runner.last_runs()


def _pid_alive(pid, proc_started=None):
    from directive_queue_mcp import runner
    return runner.pid_alive(pid, proc_started)


def _repo_dirs(settings) -> list[Path]:
    """Git checkouts under the workspace minus protected repos. A directory
    listing only - /head's "main sha per configured repo" must not pay for the
    directive-file scan collective.build does."""
    from directive_queue_mcp import scanner
    try:
        paths = scanner.discover_repos(Path(settings.workspace))
    except Exception:
        return []
    protected = {str(p).lower() for p in getattr(settings, "protected", ()) or ()}
    return [p for p in paths if p.name.lower() not in protected]


def _is_sha(text: str) -> bool:
    return len(text) == 40 and all(c in "0123456789abcdef" for c in text)


def _ref_from_files(repo: Path, branch: str) -> str | None | bool:
    """refs/heads/<branch>'s sha read straight off .git (loose ref, then
    packed-refs) - no process per repo, which is what keeps /head cheap. None
    when .git is readable and holds no such branch; False when .git is not a
    plain directory (a worktree or submodule's gitfile), so the caller asks git."""
    gitdir = Path(repo) / ".git"
    if not gitdir.is_dir():
        return False
    try:
        loose = (gitdir / "refs" / "heads" / branch).read_text(encoding="utf-8").strip()
    except OSError:
        loose = ""
    if _is_sha(loose):
        return loose
    try:
        packed = (gitdir / "packed-refs").read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    want = f"refs/heads/{branch}"
    for line in packed:
        sha, _, name = line.partition(" ")
        if name.strip() == want and _is_sha(sha):
            return sha
    return None


def default_seams() -> SimpleNamespace:
    return SimpleNamespace(
        tailnet_ip=tailnet_ip,
        build=lambda settings: _collective().build(settings),
        last_runs=_last_runs, pid_alive=_pid_alive, route=_route,
        speaks_for=_speaks_for,
        probe=lambda url, token: fastpath.probe_status(url, token),
        task_registered=task_registered, stat=os.stat,
        git=lambda *a, **k: _collective()._git(*a, **k), repos=_repo_dirs, monotonic=time.monotonic,
        wall=time.time,
        reload_settings=lambda path: config.load(path),
    )


def _all_seams(seams) -> SimpleNamespace:
    merged = dict(vars(default_seams()))
    if seams is not None:
        merged.update(vars(seams))
    return SimpleNamespace(**merged)


def _log(settings, line: str) -> None:
    """One line in chat.log - relayed commands are chat traffic. The token is
    never logged; actor/channel/command are what an operator needs to see."""
    try:
        settings.state_dir.mkdir(parents=True, exist_ok=True)
        with open(settings.state_dir / "chat.log", "a", encoding="utf-8") as handle:
            handle.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {line}\n")
    except OSError:
        pass


def _elapsed(started, now: datetime) -> int | None:
    try:
        return max(0, round((now - datetime.fromisoformat(str(started))).total_seconds()))
    except (TypeError, ValueError):
        return None


class App:
    """The request surface. The handler is a thin shell over this, so tests drive
    get()/post() directly and never open a socket."""

    def __init__(self, settings, *, seams=None):
        self.settings = settings
        self.seams = _all_seams(seams)
        self._auth_failures: dict[str, list[float]] = {}
        self._prev_logged: dict[str, float] = {}   # remote -> monotonic of its last grace-auth line
        self._status_cache: tuple[float, dict] | None = None   # (monotonic, doc)
        self._settings_mtime = self._stat_source()

    def _stat_source(self):
        source = getattr(self.settings, "source", None)
        if source is None:
            return None
        try:
            return self.seams.stat(source).st_mtime
        except OSError:
            return None

    def _auth(self, headers, remote: str = "") -> tuple[int, dict] | None:
        """None when the call may proceed, else (status, error-body). Compared in
        constant time; a missing token file is a service problem (503), a missing
        or wrong presented token is the caller's (401) - never a fallback.
        Failures are counted per caller address: AUTH_MAX_FAILURES inside
        AUTH_WINDOW_S returns 429 for the rest of the window without even
        comparing the token, and a successful auth clears the caller's count."""
        now = time.monotonic()
        failures = [t for t in self._auth_failures.get(remote, ())
                    if now - t < AUTH_WINDOW_S]
        if len(failures) >= AUTH_MAX_FAILURES:
            self._auth_failures[remote] = failures
            return 429, {"error": "too many failed fastpath auth attempts; wait a minute"}
        token, why = token_state(self.settings, stat=self.seams.stat)
        if token is None:
            return 503, {"error": f"fastpath not configured: {why}"}
        sent = headers.get(fastpath.TOKEN_HEADER, "")
        match = hmac.compare_digest(sent, token)
        prev = _prev_state(self.settings, stat=self.seams.stat)
        on_prev = prev is not None and hmac.compare_digest(sent, prev[0])
        if on_prev:
            match = True
        if not sent or not match:
            failures.append(now)
            self._auth_failures[remote] = failures
            if len(failures) == AUTH_MAX_FAILURES:
                _log(self.settings, f"relay: {remote or 'unknown'} throttled after "
                     f"{AUTH_MAX_FAILURES} failed fastpath auths in {AUTH_WINDOW_S}s")
            return 401, {"error": "missing or wrong fastpath token"}
        if on_prev:
            self._log_prev_auth(remote, prev[1], prev[2])
        self._auth_failures.pop(remote, None)
        return None

    def _log_prev_auth(self, remote: str, age_h: float, grace_h: float) -> None:
        """The rotated-out-token notice: one chat.log line per caller per hour
        (not per call), so the peer that never repointed is visible before its
        window ends. The token itself is never logged."""
        now = self.seams.monotonic()
        if now - self._prev_logged.get(remote, -PREV_LOG_S) < PREV_LOG_S:
            return
        self._prev_logged[remote] = now
        _log(self.settings, f"relay: {remote or 'unknown'} authenticated on the "
             f"rotated-out token ({age_h:.0f}h into a {grace_h:g}h grace); "
             "repoint its peers[] entry")

    def get(self, path: str, query: str = "") -> tuple[int, dict]:
        if path == "/status":
            return 200, self._status_doc()
        if path == "/head":
            return 200, self._head()
        if path == "/runs":
            return 200, {"runs": self._runs()}
        if path == "/claims":
            live = leases.load(self.settings.state_dir, now=self.seams.wall())
            return 200, {"claims": list(live.values())}
        if path == "/mail":
            return self._mail_read(query)
        return 404, {"error": f"no such endpoint: {path}"}

    def _mail_store(self):
        """This install's mailbox store - the hub's file when [mailbox] store is
        set, else the per-install local store (mailbox_peer_transports)."""
        from agentflow_loop import mailbox_peer_transports as mpt
        from directive_queue_mcp import mailbox_client
        block = mailbox_client.config_block(
            {"AGENTFLOW_CONFIG": str(getattr(self.settings, "source", "") or "")})
        store = mpt.local_store(block, self.settings.state_dir,
                                install=self.settings.name)
        if store is None:
            raise ValueError("no local store configured")
        return store

    def _mail_read(self, query: str) -> tuple[int, dict]:
        """GET /mail?to=<name>: the local store's view for that name - a peer's
        read merges it like a hub's, de-duplicated by mid."""
        to = urllib.parse.parse_qs(query).get("to", [""])[0]
        if not to:
            return 400, {"error": "to is required"}
        try:
            msgs = self._mail_store().inbox(to, 0, key="")
        except Exception as exc:                                # noqa: BLE001
            return 500, {"error": f"{type(exc).__name__}: {exc}"}
        return 200, {"messages": msgs}

    def _mail_write(self, body: dict) -> tuple[int, dict]:
        """POST /mail {mail: <record>}: admit a peer's mail record into this
        install's own store verbatim - a courier, like the hub's admit."""
        rec = body.get("mail")
        if not isinstance(rec, dict) or not str(rec.get("mid") or ""):
            return 400, {"error": "mail record with mid is required"}
        try:
            _msg, _new = self._mail_store().admit(dict(rec))
        except Exception as exc:                                # noqa: BLE001
            return 400, {"error": f"mail refused: {exc}"}
        return 201, {"stored": str(rec["mid"]), "new": bool(_new)}

    def _fresh_status(self) -> dict | None:
        """The cached /status document while it is under STATUS_CACHE_S old."""
        cached = self._status_cache
        if cached is not None and self.seams.monotonic() - cached[0] < STATUS_CACHE_S:
            return cached[1]
        return None

    def _reload_if_changed(self) -> None:
        """Picks up an edited agentflow.toml before the next status build - a
        long-lived collective-serve process otherwise keeps publishing ceilings
        from whatever Settings it started with, even after tick's own per-run
        reload already sees the new numbers (2026-09-25 Tower:
        max_runs_per_day 20->400 kept reading 'Devin PAUSED (22/20)' until the
        task was restarted)."""
        source = getattr(self.settings, "source", None)
        if source is None:
            return
        try:
            mtime = self.seams.stat(source).st_mtime
        except OSError:
            return
        if mtime == self._settings_mtime:
            return
        try:
            new_settings = self.seams.reload_settings(source)
        except Exception:                # noqa: BLE001 - a bad edit must not crash the server
            return
        self.settings = new_settings
        self._settings_mtime = mtime
        self._status_cache = None        # the cached doc was built from the old ceilings

    def _status_doc(self) -> dict:
        """The live document, at most STATUS_CACHE_S old. /status is the build
        a peer used to pay ~3.7s for on every poll; the cache is in memory and
        per process, which is exactly the intended scope."""
        self._reload_if_changed()
        doc = self._fresh_status()
        if doc is None:
            doc = self.seams.build(self.settings)
            self._status_cache = (self.seams.monotonic(), doc)
        return doc

    def _head(self) -> dict:
        """The frequent-polling document - everything a peer needs before a
        queue decision, without the workspace scan or budget /status pays for.
        queue_counts comes from the fresh /status cache when one exists, else
        the last published status/<install> document; /head never builds."""
        return {"install": self.settings.name,
                "updated_at": datetime.now().isoformat(timespec="seconds"),
                "head": self._repo_heads(),
                "runs": self._runs(),
                "queue_counts": self._queue_counts(),
                "recent_events": peer_events.recent(self.settings.state_dir,
                                                    HEAD_EVENTS)}

    def _main_sha(self, path: Path) -> str | None:
        """main's sha, else master's; read off .git's ref files, with git itself
        only for a checkout whose .git is not a plain directory."""
        for branch in ("main", "master"):
            sha = _ref_from_files(path, branch)
            if sha is False:
                code, out = self.seams.git(path, "rev-parse", "--verify", "-q",
                                           f"refs/heads/{branch}")
                sha = out.strip() if code == 0 and out.strip() else None
            if sha:
                return sha
        return None

    def _repo_heads(self) -> dict:
        """{repo: main sha} for each workspace checkout (main, else master)."""
        heads = {}
        for path in self.seams.repos(self.settings) or []:
            sha = self._main_sha(Path(path))
            if sha:
                heads[Path(path).name] = sha
        return heads

    def _queue_counts(self) -> dict:
        """{label: count} from the fresh /status cache or the last published
        document - both cheap reads; a cold /head never pays for a build."""
        doc = self._fresh_status()
        if doc is None:
            doc = self._published_doc()
        queue = doc.get("queue") if isinstance(doc, dict) else None
        counts = {}
        if isinstance(queue, dict):
            named = queue.get("agentflow") if isinstance(queue.get("agentflow"), dict) else {}
            other = queue.get("other") if isinstance(queue.get("other"), dict) else {}
            for label in _collective().QUEUE_LABELS:
                n = len(named.get(label) or [])
                try:
                    n += int(other.get(label) or 0)
                except (TypeError, ValueError):
                    pass
                if n:
                    counts[label] = n
        return counts

    def _published_doc(self) -> dict | None:
        """status.json on this install's status branch - the document peers
        read off the git plane when the fast path is down."""
        try:
            code, out = self.seams.git(REPO_ROOT, "show",
                                       f"refs/heads/status/{self.settings.name}:status.json")
        except Exception:
            return None
        if code != 0:
            return None
        try:
            doc = json.loads(out)
        except ValueError:
            return None
        return doc if isinstance(doc, dict) else None

    def _runs(self) -> dict:
        now = datetime.now()
        named, other = [], 0
        from directive_queue_mcp import runner
        for rec in (self.seams.last_runs() or {}).values():
            if not runner.record_alive(rec, self.seams.pid_alive, now):   # a reused pid is not a run
                continue
            if str(rec.get("repo", "")).lower() == "agentflow":
                named.append({"repo": rec.get("repo"), "file": rec.get("file"),
                              "pid": rec.get("pid"), "started": rec.get("started"),
                              "elapsed_s": _elapsed(rec.get("started"), now),
                              "liveness": "unverified" if rec.get("proc_started") is None else "verified"})
            else:
                other += 1
        return {"agentflow": named, "other_count": other}

    def _announce(self, body: dict) -> tuple[int, dict]:
        """Record one peer event; 400 on an unknown kind. Recording is the whole
        job - a peer's event never re-authors local queue state."""
        kind = str(body.get("kind") or "")
        if kind not in peer_events.KIND_FIELDS:
            return 400, {"error": f"unknown announce kind {kind!r}"}
        stored = peer_events.record(self.settings.state_dir, body)
        if stored is None:
            return 500, {"error": "could not record the event"}
        return 202, {"recorded": kind}

    def _claim(self, body: dict) -> tuple[int, dict]:
        """The advisory same-install lease: free or expired -> 201 granted;
        held by the same actor -> 200, the lease renewed; held by another
        actor and unexpired -> 409 naming the holder and the claim's age.
        `release: true` is the DELETE spelling - only the holder may free.
        The whole load-decide-save runs under leases.locked: this server is a
        ThreadingHTTPServer, so a split check-then-act could grant one key to
        two racing actors or let one claim erase another's."""
        kind = str(body.get("kind") or "directive").strip() or "directive"
        key = str(body.get("key") or "").strip()
        actor = str(body.get("actor") or "").strip()
        if not key or not actor:
            return 400, {"error": "key and actor are required"}
        if body.get("release"):
            return self._release({"kind": kind, "key": key, "actor": actor})
        cap = leases.DRAFT_MAX_TTL_S if kind == leases.DRAFT_KIND else leases.MAX_TTL_S
        ttl = leases.clamp_ttl(body.get("ttl_s") or leases.DEFAULT_TTL_S, cap=cap)
        now = self.seams.wall()
        ck = f"{kind}:{key}"
        with leases.locked(self.settings.state_dir, now=now) as held:
            existing = held.get(ck)
            if existing is not None:
                if str(existing.get("holder") or "") == actor:
                    entry = {**existing, "ttl_s": ttl, "expires_at": now + ttl}
                    held[ck] = entry
                    if not leases.save(self.settings.state_dir, held):
                        return 500, {"error": "could not record the claim"}
                    return 200, entry
                return 409, self._held_body(existing, now, key)
            entry = {"kind": kind, "key": key, "holder": actor, "ttl_s": ttl,
                     "claimed_at": now, "expires_at": now + ttl}
            held[ck] = entry
            if not leases.save(self.settings.state_dir, held):
                return 500, {"error": "could not record the claim"}
            return 201, entry

    @staticmethod
    def _held_body(existing: dict, now: float, key: str) -> dict:
        try:
            age = max(0, round(now - float(existing.get("claimed_at") or now)))
        except (TypeError, ValueError):
            age = 0
        return {"holder": existing.get("holder"), "key": key,
                "claimed_at": existing.get("claimed_at"), "age_s": age}

    def _release(self, body: dict) -> tuple[int, dict]:
        """Free a claim: only its holder may release; 200 either way when the
        claim is already free or expired (releasing nothing is not a conflict).
        The load-decide-save is under leases.locked for the same reason _claim
        is - a release racing a claim must not resurrect or erase the loser."""
        kind = str(body.get("kind") or "directive").strip() or "directive"
        key = str(body.get("key") or "").strip()
        actor = str(body.get("actor") or "").strip()
        if not key or not actor:
            return 400, {"error": "key and actor are required"}
        now = self.seams.wall()
        ck = f"{kind}:{key}"
        with leases.locked(self.settings.state_dir, now=now) as held:
            existing = held.get(ck)
            if existing is None:
                return 200, {"released": key, "was_held": False}
            if str(existing.get("holder") or "") != actor:
                return 409, self._held_body(existing, now, key)
            del held[ck]
            if not leases.save(self.settings.state_dir, held):
                return 500, {"error": "could not record the release"}
            return 200, {"released": key, "was_held": True}

    def delete(self, path: str, body: dict) -> tuple[int, dict]:
        if path == "/claim":
            return self._release(body)
        return 404, {"error": f"no such endpoint: {path}"}

    def post(self, path: str, body: dict) -> tuple[int, dict]:
        if path == "/announce":
            return self._announce(body)
        if path == "/mail":
            return self._mail_write(body)
        if path == "/claim":
            return self._claim(body)
        if path != "/command":
            return 404, {"error": f"no such endpoint: {path}"}
        command = str(body.get("command") or "").strip()
        if not command:
            return 400, {"error": "command is required"}
        actor = str(body.get("actor") or "").strip()
        if not actor:
            # A command whose origin is unknown is refused, not defaulted to the
            # peer install's name - the relay must never re-author.
            return 400, {"error": "actor is required - the relay carries the caller's identity"}
        install = str(body.get("install") or "").strip()
        if not install:
            # The actor binding's second factor. A peer on an older version
            # sends no install at all - the message names the upgrade.
            return 400, {"error": "install is required - the relay client sends it; "
                                  "a peer without it is running an older version"}
        channel = str(body.get("channel") or "").strip() or "relay"
        peers = {str(s.get("install")) for s in
                 (getattr(self.settings, "collective", None) or {}).get("peers") or []
                 if isinstance(s, dict) and s.get("install")}
        refused = relay_actor.relay_actor_verdict(
            install, actor, relay_actor.command_kind(command),
            peers=peers, speaks_for=self.seams.speaks_for)
        if refused is not None:
            _log(self.settings, f"relay: {actor}@{install} via {channel}: "
                                f"{command[:60]!r} refused: {refused}")
            return 403, {"error": refused}
        from agentflow_chat.message import Message
        # chat_id "relay" marks the conversation key: there is no chat on this
        # install to answer into, so an `ask` reply goes to the owner chat
        # (serve._answer_target) instead of a dead channel id.
        msg = Message(channel, "relay", actor, command)
        try:
            reply = self.seams.route(self.settings, msg)
        except Exception as exc:
            _log(self.settings, f"relay: {actor}@{install} via {channel}: "
                                f"{command[:60]!r} failed: {exc}")
            return 500, {"error": f"router failed: {exc}"}
        _log(self.settings, f"relay: {actor}@{install} via {channel}: "
                            f"{command[:60]!r} -> {reply.text[:60]!r}")
        return 200, {"reply": reply.text, "who": reply.who}


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, payload: dict) -> None:
            raw = json.dumps(payload, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _authorised(self) -> bool:
            refused = app._auth(self.headers, self.client_address[0])
            if refused is None:
                return True
            self._send(*refused)
            return False

        def do_GET(self):
            if not self._authorised():
                return
            try:
                parts = urllib.parse.urlsplit(self.path)
                status, payload = app.get(parts.path, query=parts.query)
            except Exception as exc:
                status, payload = 500, {"error": f"{type(exc).__name__}: {exc}"}
            self._send(status, payload)

        def _json_body(self) -> dict | None:
            """The request body as an object, or None after a 400 was sent."""
            try:
                length = max(0, min(int(self.headers.get("Content-Length") or 0), 64_000))
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                if not isinstance(body, dict):
                    raise ValueError("not an object")
            except (ValueError, UnicodeDecodeError):
                self._send(400, {"error": "body must be a JSON object"})
                return None
            return body

        def do_POST(self):
            if not self._authorised():
                return
            body = self._json_body()
            if body is None:
                return
            try:
                status, payload = app.post(urllib.parse.urlsplit(self.path).path, body)
            except Exception as exc:
                status, payload = 500, {"error": f"{type(exc).__name__}: {exc}"}
            self._send(status, payload)

        def do_DELETE(self):
            if not self._authorised():
                return
            body = self._json_body()
            if body is None:
                return
            try:
                status, payload = app.delete(urllib.parse.urlsplit(self.path).path, body)
            except Exception as exc:
                status, payload = 500, {"error": f"{type(exc).__name__}: {exc}"}
            self._send(status, payload)

        def log_message(self, fmt, *args):   # quiet console; relay lines go to chat.log
            pass

    return Handler


class _Server(ThreadingHTTPServer):
    # http.server sets SO_REUSEADDR, which on Windows lets a second server bind the
    # same port and split the requests with the first. A second start must fail.
    allow_reuse_address = False
    daemon_threads = True


def serve(settings, *, port: int | None = None, seams=None) -> int:
    """Bind the tailnet IP and serve until stopped. Fails closed: no tailnet IP,
    no readable token or no port means a clear error and a nonzero exit, never a
    wider bind or an unauthenticated listener."""
    seams = _all_seams(seams)
    ip = seams.tailnet_ip()
    if not ip or not is_tailnet(ip):
        if ip:
            print(f"collective-serve: {ip!r} is not a tailnet address "
                  "(100.64.0.0/10) - the fast path never binds LAN or WAN",
                  file=sys.stderr)
        else:
            print("collective-serve: no tailnet IPv4 - `tailscale ip -4` gave nothing; "
                  "the fast path never binds LAN or WAN", file=sys.stderr)
        return 2
    token, why = token_state(settings, stat=seams.stat)
    if token is None:
        print(f"collective-serve: {why} - refusing to serve unauthenticated", file=sys.stderr)
        return 2
    conf = getattr(settings, "collective", None) or {}
    try:
        port = int(port or conf.get("fastpath_port") or fastpath.DEFAULT_PORT)
    except (TypeError, ValueError):
        print(f"collective-serve: bad fastpath_port {conf.get('fastpath_port')!r}", file=sys.stderr)
        return 2
    app = App(settings, seams=seams)
    try:
        server = _Server((ip, port), make_handler(app))
    except OSError as exc:
        print(f"collective-serve: cannot bind {ip}:{port}: {exc}", file=sys.stderr)
        return 2
    print(f"collective-serve: http://{ip}:{port}/ (tailnet only)", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


def fastpath_checks(settings, *, seams=None, pulse=False, now=None,
                    proxy: str = "") -> list[tuple[bool, str]]:
    """`agentflow doctor` lines for the fast path: tailnet IP present, token file
    readable, each configured peer's /status answering. Empty when no fastpath
    config exists at all - a git-plane-only install is a valid install.

    pulse=True marks the pulse's own doctor pass: a peer still inside its
    peer_health backoff window is reported "unreachable since ..." without
    paying another probe timeout, and every real probe records its outcome.
    The default is the hand-run doctor: backoff is ignored and every peer is
    probed for real. `proxy` is the resolved [mailbox] proxy the doctor passes
    down - the default probe hands it to relay.probe_status, which rides it for
    non-loopback peers. An injected `probe` seam keeps its (url, token)
    signature and never sees it."""
    conf = getattr(settings, "collective", None) or {}
    peers = [s for s in conf.get("peers") or [] if isinstance(s, dict)]
    if not conf.get("fastpath_token_file") and not any(fastpath.peer_url(s) for s in peers):
        return []
    probe = (vars(seams).get("probe") if seams is not None else None) or \
        (lambda url, token: fastpath.probe_status(url, token, proxy=proxy))
    seams = _all_seams(seams)
    health = peer_health.PeerHealth(settings) if pulse else None
    now = now or datetime.now()
    out = []
    ip = seams.tailnet_ip()
    out.append((bool(ip), "fastpath: tailnet IPv4 "
               + (ip or "missing (`tailscale ip -4` gave nothing)")))
    if ip and not is_tailnet(ip):
        out.append((is_tailnet(ip), f"fastpath: tailnet ip {ip}"))
    token, why = token_state(settings, stat=seams.stat)
    out.append((token is not None, f"fastpath: token {'readable' if token else why}"))
    prev = _prev_state(settings, now=now.timestamp(), stat=seams.stat)
    if prev is not None:
        out.append((False, f"fastpath: rotated token still accepted for "
                           f"{prev[2] - prev[1]:.0f}h - confirm every peer switched"))
    task = install_task.SERVERS["collective"][0]
    registered = seams.task_registered(task)
    if registered is None:
        out.append((True, f"fastpath: '{task}' scheduled-task check unavailable"))
    elif registered:
        out.append((True, f"fastpath: '{task}' scheduled task registered"))
    else:
        out.append((False, f"fastpath: '{task}' scheduled task not registered - "
                           "run `agentflow install-task collective`"))
    for spec in peers:
        name = str(spec.get("install") or "?")
        if name != "?" and not _sign_pub_on_main(name):
            # Info only: /command from this peer is still token-gated - the
            # signed request that would prove the install field is the named
            # follow-up, not this directive.
            out.append((True, f"relay: peer {name} has no .pub.sign on main - "
                              "/command from it is token-only"))
        url = fastpath.peer_url(spec)
        if not url:
            continue
        if health is not None and not health.should_probe(url, now):
            # the standing row is once per backoff window, not once per beat
            if health.report_backoff(url, now, site="fastpath_checks"):
                out.append((False, f"fastpath: peer {name} {health.backoff_note(url)}"))
            continue
        ptoken, pwhy = fastpath.peer_token(spec, conf)
        if ptoken is None:
            out.append((False, f"fastpath: peer {name} not probed ({pwhy})"))
            continue
        try:
            ok, detail = probe(url, ptoken)
        except Exception as exc:
            ok, detail = False, str(exc)
        if health is not None:
            health.record(url, bool(ok), now)
        if not ok and str(detail).startswith("HTTP 401"):
            detail = (f"401 using token file {fastpath.peer_token_file(spec, conf)}: "
                      "the peer does not accept this token: ask it to Taildrop its "
                      "current token, or run `agentflow fastpath rotate` there")
        out.append((ok, f"fastpath: peer {name} {detail}"))
    return out
