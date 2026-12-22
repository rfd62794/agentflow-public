"""Session identification for mail actors: who, among several sessions that all speak
as one actor, actually wrote this message.

Mail is signed by the INSTALL's key, so the `[signed tower-b]` mark `mailbox read`
shows proves only the machine - two Claude sessions (a Claude Code terminal and Claude
Desktop, say) sending as `robert-claude-tower` read identically. This module adds the
missing layer, derived from the environment and the process tree - never typed by the
agent:

- `derive()` -> a `Session`: client (claude-code | claude-desktop | devin | agy |
  unknown-client), an 8-char session id when the client has one, the client's pid and
  its start time. Label: `claude-code ea8a5202 pid 56708 started 14:37`.
- a per-actor LEASE file `<state_dir>/session-leases/<actor>.json` names the session
  that most recently sent or beat as that actor. `check()` compares the caller to it:
  same session refreshes the stamp; a different session while the holder is live and
  fresh is a 'second' (the holder keeps the lease, the challenger is recorded); a
  holder whose pid is dead, or silent for STALE_MINUTES, is taken over.
- `stamp_text()` appends `[session <label>]` to every outgoing message (next to the
  read-time signature) and, for a second session, prefixes
  `[2nd session on <actor>: <label> (lease held by <label2>)]`.

Everything fails soft: unreadable env, unwritable state dir, a process-API failure all
degrade to 'unknown-client' / no lease, never to a failed send. Hard refusal of a
second session is opt-in only (`AGENTFLOW_SESSION_STRICT=1`, `--refuse-2nd-session`).
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

#: A lease whose last stamp is older than this is stale: a crashed or abandoned holder
#: must be replaceable. Beats run every 5m (backing off to 10m when quiet) and the
#: Devin stand-in takes over at 15m of silence, so 20m = twice the slowest beat and
#: past the stand-in threshold. Override: AGENTFLOW_SESSION_LEASE_MINUTES.
STALE_MINUTES = 20
LEASE_DIR = "session-leases"
UNKNOWN = "unknown-client"
MAX_TEXT_LEAVE = 400        # stamps ride the head of a message that would overflow

_SLUG = re.compile(r"[^A-Za-z0-9._-]")
_UNSAFE = re.compile(r"[\x00-\x1f\x7f\[\]]")


def _clean(value, limit: int = 80) -> str:
    """A stamp field from env or a lease file, made safe to print inside one
    `[...]` stamp line: no control characters, newlines or brackets, bounded."""
    return _UNSAFE.sub("", str(value if value is not None else ""))[:limit].strip()


@dataclass(frozen=True)
class Session:
    client: str = UNKNOWN
    sid: str = ""                 # first 8 chars of the client's session id
    pid: int = 0
    started: float | None = None  # epoch seconds
    mcp_actor: str = ""           # DQ_ACTOR: the actor this client's queue MCP acts as
    code: str = ""                # short HEAD of the checkout whose code is sending

    @property
    def key(self) -> str:
        return self.sid or f"{self.client}:{self.pid}"

    @property
    def label(self) -> str:
        parts = [_clean(self.client)]
        if self.sid:
            parts.append(_clean(self.sid))
        if self.pid:
            parts.append(f"pid {self.pid}")
        if self.started:
            parts.append("started " + time.strftime("%H:%M", time.localtime(self.started)))
        return " ".join(parts)

    @property
    def stamp_label(self) -> str:
        """label plus the display-only facts: the client's own MCP actor and the code
        commit it loaded (a stale MCP/CLI shows up as an old commit)."""
        extra = ((f" mcp-actor {_clean(self.mcp_actor)}" if self.mcp_actor else "")
                 + (f" code {_clean(self.code)}" if self.code else ""))
        return self.label + extra

    def as_dict(self) -> dict:
        return {"client": self.client, "sid": self.sid, "pid": self.pid,
                "started": self.started, "key": self.key, "label": self.label,
                "mcp_actor": self.mcp_actor, "code": self.code}


@dataclass
class Seams:
    """Everything environmental, replaceable in tests."""
    chain: object = None            # () -> list of {pid, name, path, started}
    ppid: object = os.getppid       # () -> int
    session_record: object = None   # (pid) -> dict | None  (~/.claude/sessions/<pid>.json)
    pid_alive: object = None        # (pid) -> bool
    now: object = time.time         # () -> epoch seconds
    code_commit: object = None      # () -> short git HEAD of the running code, or ""
    registered_actors: object = None  # () -> set of actor names in docs/identity/*.actors

    def __post_init__(self):
        if self.registered_actors is None:
            self.registered_actors = registered_actors
        if self.chain is None:
            def _chain():
                from agentflow_loop import session_proc
                return session_proc.chain()
            self.chain = _chain
        if self.session_record is None:
            self.session_record = _claude_session_record
        if self.pid_alive is None:
            self.pid_alive = _pid_alive
        if self.code_commit is None:
            self.code_commit = _code_commit


def _claude_session_record(pid: int) -> dict | None:
    try:
        p = Path.home() / ".claude" / "sessions" / f"{int(pid)}.json"
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:                                            # noqa: BLE001
        return None


_CODE_COMMIT: list = []         # per-process cache: [value] once computed


def _code_commit() -> str:
    """Short HEAD of the checkout this package was loaded from, cached for the process.
    '' when the package is not inside a git checkout of its own (an installed copy in
    site-packages, a tarball under some unrelated repo), git is missing or slow. One
    bounded `git rev-parse` with no console window; never raises."""
    if _CODE_COMMIT:
        return _CODE_COMMIT[0]
    value = ""
    try:
        import subprocess
        here = Path(__file__).resolve()
        if "site-packages" not in here.parts:
            out = subprocess.run(
                ["git", "-C", str(here.parent), "rev-parse", "--show-toplevel",
                 "--short=8", "HEAD"], capture_output=True, text=True, timeout=3,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            lines = out.stdout.split()
            if out.returncode == 0 and len(lines) == 2 \
                    and Path(lines[0]).resolve() in here.parents:
                value = lines[1]
    except Exception:                                            # noqa: BLE001
        value = ""
    _CODE_COMMIT.append(value)
    return value


def registered_actors() -> set:
    """Every actor name registered in docs/identity/*.actors of the checkout this
    package lives in (the per-install mail-name lists); empty when not in a checkout."""
    names: set = set()
    try:
        for f in (Path(__file__).resolve().parents[3] / "docs" / "identity").glob("*.actors"):
            for line in f.read_text(encoding="utf-8").splitlines():
                line = line.split("#", 1)[0].strip()
                if line:
                    names.add(line)
    except Exception as exc:                                     # noqa: BLE001
        print(f"session_identity: actor lists unreadable ({type(exc).__name__}); "
              "no registered actors", file=sys.stderr)
    return names


def _pid_alive(pid: int) -> bool:
    try:
        from directive_queue_mcp import runner
        return bool(runner.pid_alive(int(pid)))
    except Exception:                                            # noqa: BLE001
        return True                  # cannot prove it dead - never steal a lease


def _classify(proc: dict) -> str:
    """Client for one ancestor process, '' when it is not a recognised client. Claude
    Desktop and Claude Code are both Claude.exe/claude.exe (Windows image names are
    case-insensitive), so the install path decides: the Desktop app lives under
    WindowsApps\\Claude_* (or an ...\\app\\Claude.exe), Code under ~/.local/bin."""
    name = str(proc.get("name") or "").lower()
    path = str(proc.get("path") or "").lower().replace("/", "\\")
    if name.startswith("claude"):
        if "windowsapps" in path or "\\claude_" in path or "\\app\\claude" in path \
                or "\\programs\\claude" in path or "\\anthropicclaude" in path:
            return "claude-desktop"
        return "claude-code"
    if name.startswith(("devin", "windsurf")):
        return "devin"
    if name.startswith("agy") or "antigravity" in name or "\\agy\\" in path or "antigravity" in path:
        return "agy"
    return ""


def _nearest_client(chain: list) -> tuple | None:
    """(client, pid, started) of the nearest recognised ancestor; for a Claude app the
    topmost contiguous same-client process (the app, not a helper under it)."""
    for i, proc in enumerate(chain):
        found = _classify(proc)
        if not found:
            continue
        top = proc
        for outer in chain[i + 1:]:
            if _classify(outer) != found:
                break
            top = outer
        return found, int(top.get("pid") or 0), top.get("started")
    return None


def derive(env: dict | None = None, seams: Seams | None = None) -> Session:
    """This process's session. Env first (Claude Code exports CLAUDE_CODE_SESSION_ID,
    CLAUDE_PID and CLAUDE_CODE_ENTRYPOINT to every tool it runs), then the nearest
    recognised ancestor process, else 'unknown-client'. Never raises."""
    try:
        env = os.environ if env is None else env
        seams = seams or Seams()
        client_override = str(env.get("AGENTFLOW_SESSION_CLIENT") or "").strip()
        sid = (str(env.get("AGENTFLOW_SESSION_ID") or env.get("CLAUDE_CODE_SESSION_ID")
                   or env.get("ANTIGRAVITY_CONVERSATION_ID") or "").strip())[:8]
        client, pid, started = "", 0, None
        try:
            pid = int(env.get("CLAUDE_PID") or 0)
        except (TypeError, ValueError):
            pid = 0
        if env.get("CLAUDE_CODE_SESSION_ID") or env.get("CLAUDECODE"):
            client = "claude-desktop" \
                if "desktop" in str(env.get("CLAUDE_CODE_ENTRYPOINT") or "").lower() \
                else "claude-code"
        elif env.get("ANTIGRAVITY_AGENT") or env.get("ANTIGRAVITY_CONVERSATION_ID"):
            client = "agy"
        explicit = bool(env.get("AGENTFLOW_SESSION_ID"))
        if client and pid:
            rec = seams.session_record(pid) or {}
            if rec.get("startedAt") and (
                    not sid or str(rec.get("sessionId") or "").startswith(sid)):
                started = float(rec["startedAt"]) / 1000.0
        chain = None
        if client and not explicit:
            # A headless Devin launched from a Claude/Agy session inherits the parent env;
            # when the nearest recognised ancestor is a devin process, it is the sender.
            chain = seams.chain() or []
            near = _nearest_client(chain)
            if near and near[0] == "devin":
                client, pid, started, sid = near[0], near[1], near[2], ""
            elif client == "agy" and near and near[0] == "agy" and not pid:
                pid, started = near[1], near[2]
        if client == "agy" and not pid:
            pid = int(seams.ppid() or 0)
        if not client:
            near = _nearest_client(chain if chain is not None else (seams.chain() or []))
            if near:
                client, pid, started = near
        if not client:
            pid = pid or int(seams.ppid() or 0)
        code = ""
        try:
            code = str(seams.code_commit() or "")
        except Exception:                                        # noqa: BLE001
            pass
        return Session(_clean(client_override or client or UNKNOWN, 40), _clean(sid, 8),
                       pid, started, _clean(env.get("DQ_ACTOR"), 64), _clean(code, 12))
    except Exception:                                            # noqa: BLE001
        return Session()


# ---- the lease -------------------------------------------------------------------------

def lease_path(state_dir, actor: str) -> Path:
    return Path(state_dir) / LEASE_DIR / (_SLUG.sub("_", str(actor)) + ".json")


def _stale_s(env=None) -> float:
    try:
        return float((env or os.environ).get("AGENTFLOW_SESSION_LEASE_MINUTES")
                     or STALE_MINUTES) * 60
    except (TypeError, ValueError):
        return STALE_MINUTES * 60.0


def _valid(data) -> bool:
    """A lease record this module can reason about: a holder dict, a numeric stamp and
    pid, a dict (or no) challenger. Anything else reads as no lease."""
    try:
        if not isinstance(data, dict) or not isinstance(data.get("holder"), dict):
            return False
        float(data.get("stamped_at"))
        int(data["holder"].get("pid") or 0)
        ch = data.get("challenger")
        if ch is not None:
            if not isinstance(ch, dict):
                return False
            float(ch.get("at") or 0)
        return True
    except Exception:                                            # noqa: BLE001
        return False


def read_lease(state_dir, actor: str) -> dict | None:
    try:
        data = json.loads(lease_path(state_dir, actor).read_text(encoding="utf-8"))
        return data if _valid(data) else None
    except Exception:                                            # noqa: BLE001
        return None


def _write(state_dir, actor: str, rec: dict) -> bool:
    """Advisory, unlocked read-modify-write via a pid-named temp file and an atomic
    replace: two sessions racing the same actor can overwrite each other's stamp. The
    lease is a warning aid, not a mutex, so a lost update only delays a warning."""
    try:
        path = lease_path(state_dir, actor)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(rec, indent=1), encoding="utf-8")
        os.replace(tmp, path)
        return True
    except Exception:                                            # noqa: BLE001
        return False


@dataclass
class Verdict:
    status: str = "none"          # none | free | mine | takeover | second
    holder: dict = field(default_factory=dict)
    age_s: float = 0.0
    wrote: bool = False
    mismatch: bool = False        # a client sending as an actor that is not its own kind
    home: str = ""                # that client's registered own actor, when one is known

    @property
    def second(self) -> bool:
        return self.status == "second"


#: Client -> the actor-name prefix its queue MCP registers under (docs/identity/
#: <install>.actors: Claude Desktop is claude-app-<install>; Claude Code / the
#: terminal overseer speak as robert-claude-<install>). A Desktop session mailing as
#: anything outside that prefix is a second voice on that identity by construction.
CLIENT_HOME_PREFIX = {"claude-desktop": "claude-app"}


def home_mismatch(me: Session, actor: str) -> bool:
    """True when `me`'s client has its own actor family and `actor` is not in it."""
    prefix = CLIENT_HOME_PREFIX.get(me.client)
    return bool(prefix) and not str(actor).startswith(prefix + "-")


def home_actor(me: Session, actor: str, registered=()) -> str:
    """The client's own actor to suggest instead of `actor` - only a name that is
    actually registered (docs/identity/*.actors), never a guessed one; '' otherwise."""
    if not home_mismatch(me, actor):
        return ""
    candidate = f"{CLIENT_HOME_PREFIX[me.client]}-{str(actor).rsplit('-', 1)[-1]}"
    return candidate if candidate in registered else ""


def holder_stale(rec: dict, now: float, seams: Seams, env=None) -> bool:
    """True when the lease's holder is gone: pid dead, or no stamp for the stale window."""
    try:
        if now - float(rec.get("stamped_at") or 0) > _stale_s(env):
            return True
        pid = int((rec.get("holder") or {}).get("pid") or 0)
        return bool(pid) and not seams.pid_alive(pid)
    except Exception:                                            # noqa: BLE001
        return False


def _same_session(holder: dict, me) -> bool:
    """The holder IS this session: same key, or the same live client process under a new
    session id (/clear and forked resumes mint a new id in the same claude.exe)."""
    me = me if isinstance(me, dict) else me.as_dict()
    if holder.get("key") and holder.get("key") == me.get("key"):
        return True
    try:
        pid = int(me.get("pid") or 0)
        return pid != 0 and holder.get("client") == me.get("client") \
            and int(holder.get("pid") or 0) == pid
    except (TypeError, ValueError):
        return False


def check(state_dir, actor: str, me: Session, seams: Seams | None = None,
          env=None) -> Verdict:
    """Stamp or contest the actor's lease. Never raises; with no state dir or an
    unwritable one the verdict is 'none' (no lease, no warning). An unparseable lease
    file reads as free and is rewritten."""
    try:
        if not state_dir or not actor:
            return Verdict()
        seams = seams or Seams()
        now = float(seams.now())
        rec = read_lease(state_dir, actor)
        mine = me.as_dict()
        fresh = {"actor": actor, "holder": mine, "stamped_at": now, "since": now}
        if home_mismatch(me, actor):
            # a Desktop client sending as the terminal actor: never takes the lease
            home = home_actor(me, actor, seams.registered_actors() or ())
            held = rec["holder"] if rec else {
                "label": f"nobody - {me.client} sessions have their own "
                         + (f"actor, {home}" if home else "claude-app-* actor"),
                "client": ""}
            wrote = False
            if rec is not None and not _same_session(rec["holder"], me):
                rec["challenger"] = {**mine, "at": now}
                wrote = _write(state_dir, actor, rec)
            age = now - float(rec.get("stamped_at") or 0) if rec else 0.0
            return Verdict("second", held, age, wrote, True, home)
        if rec is None:
            return Verdict("free", {}, 0.0, _write(state_dir, actor, fresh))
        holder = rec["holder"]
        age = now - float(rec.get("stamped_at") or 0)
        if _same_session(holder, me):
            rec.update(holder=mine, stamped_at=now)
            return Verdict("mine", holder, age, _write(state_dir, actor, rec))
        if holder_stale(rec, now, seams, env):
            return Verdict("takeover", holder, age, _write(state_dir, actor, fresh))
        rec["challenger"] = {**mine, "at": now}
        return Verdict("second", holder, age, _write(state_dir, actor, rec))
    except Exception:                                            # noqa: BLE001
        return Verdict()


def prefix_for(actor: str, me: Session, v: Verdict) -> str:
    if not v.second:
        return ""
    return (f"[2nd session on {_clean(actor)}: {me.label} "
            f"(lease held by {_clean(v.holder.get('label', '?'))})]")


def warning_for(actor: str, me: Session, v: Verdict) -> str:
    held = v.holder
    label = _clean(held.get("label", "?"))
    if v.mismatch:
        own = f"its own actor is {v.home}" if v.home else \
            "it has its own claude-app-* actor"
        fix = f"Send with --as {v.home} instead." if v.home else \
            "Send under that client's own registered actor instead."
        return (f"WARNING: 2nd session on {actor}: this is {me.label}, but {own} (its "
                f"queue MCP speaks as that). Sending as {actor} makes it a second voice "
                f"on that identity (lease: {label}). {fix}")
    return (f"WARNING: 2nd session on {actor}: this is {me.label}, but the lease is held by "
            f"{label} (client {_clean(held.get('client', '?'))}, last stamp "
            f"{int(v.age_s // 60)}m ago). Recipients cannot tell the two apart by "
            f"signature. Send as a distinct actor (e.g. {actor}-"
            f"{me.client.split('-')[-1]}) or stop one session; the lease "
            f"goes stale after {int(_stale_s() // 60)}m of silence.")


def stamp_text(text: str, me: Session, prefix: str = "") -> str:
    """The message with `[session <label>]` appended (prepended when the text is long
    enough to overflow, so the stamp stays in the signed head) and `prefix` first."""
    stamp = f"[session {me.stamp_label}]"
    if len(text) > 4000 - MAX_TEXT_LEAVE:
        body = f"{stamp}\n{text}"
    else:
        body = f"{text}\n{stamp}"
    return f"{prefix}\n{body}" if prefix else body


def strict_wanted(flag: bool = False, block: dict | None = None, env=None) -> bool:
    env = os.environ if env is None else env
    raw = str(env.get("AGENTFLOW_SESSION_STRICT") or (block or {}).get("session_strict")
              or "").strip().lower()
    return bool(flag) or raw in ("1", "true", "yes", "on")


def leases_overview(state_dir, seams: Seams | None = None, env=None) -> list[dict]:
    """One row per actor with a lease file: holder, age, live/stale, and a duplicate
    flag when a different session contested it inside the stale window. A corrupt
    lease file is skipped, never a traceback."""
    seams = seams or Seams()
    rows = []
    try:
        now = float(seams.now())
        files = sorted((Path(state_dir) / LEASE_DIR).glob("*.json"))
    except Exception:                                            # noqa: BLE001
        return rows
    for f in files:
        try:
            rec = json.loads(f.read_text(encoding="utf-8"))
            if not _valid(rec):
                continue
            holder = rec["holder"]
            stale = holder_stale(rec, now, seams, env)
            ch = rec.get("challenger") or {}
            dup = bool(ch) and not stale and not _same_session(holder, ch) \
                and now - float(ch.get("at") or 0) <= _stale_s(env)
            rows.append({"actor": _clean(rec.get("actor") or f.stem), "holder": {
                **holder, "label": _clean(holder.get("label", "?"))},
                "age_s": now - float(rec.get("stamped_at") or 0),
                "stale": stale, "duplicate": dup,
                "challenger": {**ch, "label": _clean(ch.get("label", "?"))} if dup else {}})
        except Exception:                                        # noqa: BLE001
            continue
    return rows
