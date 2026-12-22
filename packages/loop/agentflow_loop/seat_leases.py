"""Cross-host role leases for overseer seats (spec 2026-12-13 section 3.3, decision 4).

`session_identity` keeps its lease in `<state_dir>/session-leases/<actor>.json`, so a second
session on another machine or container cannot see it. A ROLE lease (who is `lead`, who is
`builder:<repo>`) lives instead on the mailbox relay branch, which every host already reaches
and which works with the hub down:

    leases/<file>.json      one JSON object, rewritten whole, one commit per change

A role key is `<part>` or `<part>:<part>` (`lead`, `builder:agentflow`), each part in the seat
character set (`seats._SEGMENT`: lowercase `[a-z0-9-]`); anything else is refused. The file name
is the key with `:` written as `_`, which is injective because `_` is not in that set.

Writes are compare-and-swap through git: read the file at the branch tip, decide, commit on
that tip and push; if the tip moved the push is refused and the decision is redone against
the new tip. The lease is an accident-preventer, not a trust boundary (spec section 4).

Record: {role, seat, holder{key,label,client,pid,host}, started, beat_at, ttl_s, state,
takeover_of?}. `state` is "held" or "released". Timestamps are ISO-8601 UTC so a runtime
without AgentFlow can read the file. A holder is live while `beat_at` is younger than `ttl_s`
(default `session_identity.STALE_MINUTES`) and, when the lease was taken on this host, its pid
still exists.

Hub fast path: `LeaseStore(hub=...)` accepts any object with `read(role) -> dict | None` and
`list() -> list[dict]`; reads try it first and fall back to the branch. Nothing implements it
yet (the hub's `/presence` table would add a lease kind); writes always go to the branch.

Second holders only WARN on `lease beat` until `SECOND_HOLDER_HARD_STOP` flips (decision 6:
warn for the first week after cross-host leases ship - this module, spec phase 3 - then stop
the beat by default); `AGENTFLOW_SEAT_HARD_STOP=1|0` overrides either way. `claim` itself
always refuses a live holder (exit 3 at the CLI).
"""

from __future__ import annotations

import json
import math
import os
import socket
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

from agentflow_loop import mailbox_relay as mr
from agentflow_loop import session_identity as si

LEASE_DIR = "leases"
RETRIES = 5
#: The longest ttl a record may claim; a larger (or garbled) one reads as this. One bad
#: record must never hold a role for practically ever.
MAX_TTL_S = 24 * 60 * 60

#: Decision 6. Flip to True one week after the PR that ships these cross-host leases merges
#: (or set AGENTFLOW_SEAT_HARD_STOP=1 on an install that wants it now).
SECOND_HOLDER_HARD_STOP = False

def hard_stop(env: dict | None = None) -> bool:
    raw = str((os.environ if env is None else env).get("AGENTFLOW_SEAT_HARD_STOP") or "") \
        .strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return SECOND_HOLDER_HARD_STOP


def check_role(role: str) -> str:
    """A validated role key: `<part>` or `<part>:<part>`, each part a seat segment."""
    from agentflow_loop.seats import _SEGMENT
    role = str(role or "")                    # never trimmed: the key IS the file name
    parts = role.split(":")
    if not role or len(parts) > 2 or not all(_SEGMENT.fullmatch(p) for p in parts):
        raise ValueError(f"role {role!r} must be <part> or <part>:<part>, each part lowercase "
                         "letters, digits or '-' (e.g. lead, builder:agentflow)")
    return role


def lease_path(role: str) -> str:
    """`leases/<key>.json` with `:` as `_`: injective, as `_` never appears in a key."""
    return f"{LEASE_DIR}/{check_role(role).replace(':', '_')}.json"


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _epoch(text) -> float:
    """Seconds since the epoch; a naive timestamp (no offset) is UTC, never local time."""
    try:
        dt = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def ttl_default(env: dict | None = None) -> int:
    """The ttl (seconds) new leases carry: AGENTFLOW_SESSION_LEASE_MINUTES * 60, in
    [1, MAX_TTL_S]. An unparsable, non-finite (`inf`, `nan`, `1e400`) or non-positive value
    means the default `session_identity.STALE_MINUTES`; it never raises."""
    default = min(int(si.STALE_MINUTES * 60), MAX_TTL_S)
    raw = (os.environ if env is None else env).get("AGENTFLOW_SESSION_LEASE_MINUTES")
    try:
        seconds = float(raw) * 60 if raw not in (None, "") else float(default)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(seconds) or seconds <= 0:
        return default
    return max(1, min(int(seconds), MAX_TTL_S))


def printable(value) -> str:
    """`value` as text safe for a terminal line: every non-printable character (ESC, CR,
    newline, bidi controls, ...) is written as its Python escape (`\\x1b`, `\\n`)."""
    return "".join(ch if ch.isprintable() else repr(ch)[1:-1] for ch in str(value))


def ttl_text(value) -> str:
    """A ttl for display: whole seconds (`1200s`, never `1200.0s`); `?` when garbled."""
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        return "?"
    return f"{int(seconds)}s" if math.isfinite(seconds) else "?"


def holder_from(session: si.Session, host: str | None = None) -> dict:
    return {"key": session.key, "label": session.label, "client": session.client,
            "pid": session.pid, "host": host if host is not None else socket.gethostname()}


@dataclass
class Result:
    status: str                 # claimed | renewed | takeover | refused | released | none
    lease: dict | None = None   # the record now on the branch (or the live holder's, refused)
    previous: dict | None = None
    problems: list = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status != "refused"


def _pid(value) -> int:
    """A recorded pid, or 0 when the record holds garbage (read records are untrusted)."""
    if isinstance(value, bool):
        return 0
    try:
        pid = int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0
    return pid if 0 < pid < 2 ** 31 else 0


def _ttl(value) -> float:
    """A record's ttl in seconds: a finite number in (0, MAX_TTL_S], else the default."""
    try:
        ttl = float(value) if value not in (None, "") and not isinstance(value, bool) else 0.0
    except (TypeError, ValueError, OverflowError):
        ttl = 0.0
    if not 0 < ttl < float("inf"):
        ttl = float(ttl_default())
    return min(ttl, float(MAX_TTL_S))


def _text(value) -> str:
    return value if isinstance(value, str) else ""


def sanitize(rec, key: str | None = None) -> dict | None:
    """A lease record read from the relay or the hub (untrusted input) in the shape the rest
    of this module relies on, or None when it is not a lease. Its `role` must be a valid key
    and, when the file's key is known, equal it (a record is never reachable under a name it
    does not carry). `holder` is a dict of plain values, `pid` a sane int, `ttl_s` bounded."""
    if not isinstance(rec, dict) or not isinstance(rec.get("role"), str):
        return None
    try:
        role = check_role(rec["role"])
    except ValueError:
        return None
    if key is not None and role != key:
        return None
    raw = rec.get("holder") if isinstance(rec.get("holder"), dict) else {}
    holder = {k: _text(raw.get(k)) for k in ("key", "label", "client", "host")}
    holder["pid"] = _pid(raw.get("pid"))
    out = {**rec, "role": role, "holder": holder, "ttl_s": _ttl(rec.get("ttl_s"))}
    for k in ("seat", "state", "started", "beat_at"):
        out[k] = _text(rec.get(k))
    return out


def live(rec: dict | None, now: float, *, host: str = "", pid_alive=None) -> bool:
    """A held, unexpired lease whose pid (when taken on this host) still exists."""
    if not rec or rec.get("state") != "held":
        return False
    ttl = _ttl(rec.get("ttl_s"))                  # a garbled record never blocks a claim
    age = now - _epoch(rec.get("beat_at"))
    if age > ttl or age < -ttl:                   # expired, or a beat from the far future
        return False
    h = rec.get("holder") if isinstance(rec.get("holder"), dict) else {}
    pid = _pid(h.get("pid"))
    if pid and host and h.get("host") == host and pid_alive is not None:
        return bool(pid_alive(pid))
    return True


def same_holder(rec: dict, seat: str, holder: dict, host: str) -> bool:
    """The caller IS the recorded holder: same seat and same session, or same live client
    process on the same host (a /clear mints a new session id in the same process)."""
    old = rec.get("holder") if isinstance(rec.get("holder"), dict) else {}
    if rec.get("seat") != seat:
        return False
    if old.get("key") and old.get("key") == holder.get("key"):
        return True
    pid = _pid(holder.get("pid"))
    return bool(pid) and old.get("host") == host and _pid(old.get("pid")) == pid \
        and old.get("client") == holder.get("client")


class LeaseStore:
    """The lease files on `branch` (a mailbox_relay.Branch, or any object with its
    fetch/read/files/_commit/git/remote/branch surface - tests pass a Branch over a local
    bare repo)."""

    def __init__(self, branch, *, now=time.time, host: str | None = None, pid_alive=None,
                 ttl_s: int | None = None, hub=None):
        self.branch = branch
        self.now = now
        self.host = socket.gethostname() if host is None else host
        self.pid_alive = pid_alive if pid_alive is not None else si._pid_alive
        self.ttl_s = ttl_s if ttl_s is not None else ttl_default()
        self.hub = hub

    # ---- reads -------------------------------------------------------------------------

    def _parse(self, text: str, key: str | None) -> dict | None:
        try:
            rec = json.loads(text)
        except (ValueError, RecursionError):
            return None
        return sanitize(rec, key)

    def read(self, role: str) -> dict | None:
        role = check_role(role)
        path = lease_path(role)
        if self.hub is not None:
            try:
                got = sanitize(self.hub.read(role), role)
                if got:
                    return got
            except Exception:                                    # noqa: BLE001
                pass                                    # the hub is only ever a fast path
        return self._parse(self.branch.read(path, self.branch.fetch()), role)

    def list(self) -> list[dict]:
        """Every lease on the branch, one fetch."""
        if self.hub is not None:
            try:
                got = [r for r in (sanitize(x) for x in self.hub.list() or []) if r]
                if got:
                    return sorted(got, key=lambda r: r["role"])
            except Exception:                                    # noqa: BLE001
                pass
        tip = self.branch.fetch()
        out = []
        for path in self.branch.files(f"{LEASE_DIR}/", tip):
            name = path.rsplit("/", 1)[-1]
            key = name[:-len(".json")].replace("_", ":") if name.endswith(".json") else ""
            rec = self._parse(self.branch.read(path, tip), key)
            if rec:
                out.append(rec)
        return sorted(out, key=lambda r: str(r.get("role")))

    def is_live(self, rec: dict | None) -> bool:
        return live(rec, float(self.now()), host=self.host, pid_alive=self.pid_alive)

    # ---- writes: compare-and-swap through git ------------------------------------------

    def _cas(self, role: str, decide, message: str) -> Result:
        """Run `decide(current_record_or_None) -> (Result, new_record_or_None)` against the
        branch tip and push the new record on that tip; redo on a moved tip."""
        path = lease_path(role)
        last = ""
        for _ in range(RETRIES):
            tip = self.branch.fetch()
            current = self._parse(self.branch.read(path, tip), role)
            result, new = decide(current)
            if new is None:
                return result
            sha = self.branch._commit(tip, {path: json.dumps(new, indent=1, sort_keys=True)
                                            + "\n"}, message)
            code, out = self.branch.git(self.branch.repo, "push", "-q", self.branch.remote,
                                        f"{sha}:refs/heads/{self.branch.branch}")
            if code == 0:
                result.lease = new
                return result
            last = out.strip()[:200]
        raise mr.RelayError(f"could not write {path} after {RETRIES} tries: {last}")

    def acquire(self, role: str, seat: str, holder: dict) -> Result:
        """Claim or renew `role`. Free, released, stale or already mine -> written;
        another live holder -> refused, nothing written."""
        role = check_role(role)
        def decide(cur):
            now = float(self.now())
            mine = bool(cur) and cur.get("state") == "held" \
                and same_holder(cur, seat, holder, self.host)
            if cur and not mine and self.is_live(cur):
                return Result("refused", cur, cur), None
            status = "renewed" if mine else ("takeover" if cur and cur.get("state") == "held"
                                             else "claimed")
            started = (cur.get("started") or _iso(now)) if mine else _iso(now)
            rec = {"role": role, "seat": seat, "holder": holder, "state": "held",
                   "started": started, "beat_at": _iso(now), "ttl_s": self.ttl_s}
            if status == "takeover":
                rec["takeover_of"] = {"seat": cur.get("seat"), "holder": cur.get("holder"),
                                      "beat_at": cur.get("beat_at"), "at": _iso(now)}
            return Result(status, None, cur), rec
        return self._cas(role, decide, f"lease {role}: {seat} acquires")

    def release(self, role: str, seat: str, holder: dict) -> Result:
        """Mark `role` released; only the holder releases (anyone may clear a dead lease)."""
        role = check_role(role)
        def decide(cur):
            if not cur or cur.get("state") != "held":
                return Result("none", cur, cur), None
            if not same_holder(cur, seat, holder, self.host) and self.is_live(cur):
                return Result("refused", cur, cur), None
            rec = {**cur, "state": "released", "released_at": _iso(float(self.now())),
                   "released_by": seat}
            return Result("released", None, cur), rec
        return self._cas(role, decide, f"lease {role}: {seat} releases")


def open_store(block: dict | None = None, repo=None, env: dict | None = None,
               **kw) -> LeaseStore | None:
    """The store on this install's relay branch, or None when the relay is off."""
    if block is None:
        from directive_queue_mcp import mailbox_client
        block = mailbox_client.config_block()
    branch = mr.open_relay(block, repo=repo, env=env)
    return LeaseStore(branch, **kw) if branch is not None else None


def second_holder_line(role: str, seat: str, rec: dict) -> str:
    """One warning line about the live holder of `role`; relay text is escaped."""
    h = rec.get("holder") if isinstance(rec.get("holder"), dict) else {}
    p = printable
    return (f"{p(role)}: held by {p(rec.get('seat'))} ({p(h.get('label') or '?')} on "
            f"{p(h.get('host') or '?')}), last beat {p(rec.get('beat_at'))}; "
            f"this is {p(seat)}")
