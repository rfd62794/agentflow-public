"""The interactive-session ledger: <state_dir>/sessions.jsonl.

The gap (Mailbox_Session_Recovery_Directive §1): a root interactive session
leaves no durable trace - the `hello` presence lease just expires, so the next
session cannot tell a dead predecessor from a live one and cannot recover its
mail cursor, interactive claims or uncommitted work. An actor name can never
prove liveness (the shared Tower actor is the known case), so this ledger's
identity is a session id anchored to a pid plus the pid's start time - the
same pid-reuse-safe check runner.record_alive makes for dispatched runs.

Append-only JSONL, one record per line, `event` as the discriminator:

- `begin` {session_id, actor, install, pid, pid_started_at, cwd, host, at}
- `beat`  {session_id, at}
- `end`   {session_id, at, reason}
- `recovered` {session_id, by, at, results} - written by session_recover.apply
  so the same predecessor is never recovered twice.

The session id is the harness's own when the environment carries one
(AGENTFLOW_SESSION_ID, else CLAUDE_SESSION_ID); without one `begin` mints a
ULID via ids.new_id() and remembers it in <state_dir>/session-current.json so
`beat`/`end` from the same cwd keep speaking for that session.

`state()` is the confirmed-dead rule (directive §2): a session is `dead` only
when it has no `end` record AND its recorded pid is dead-or-reused AND its
last beat/begin is older than DEAD_AFTER_MIN. A live pid is never dead; a
record with no pid is `unknown` and never auto-recovered; a pid record with no
start time is trusted only inside runner.UNVERIFIED_MAX_HOURS, exactly as
record_alive bounds its unverifiable records.
"""

from __future__ import annotations

import json
import os
import socket
from datetime import datetime, timedelta, timezone
from pathlib import Path

LEDGER = "sessions.jsonl"
POINTER = "session-current.json"
DEAD_AFTER_MIN = 30
ENV_SESSION = "AGENTFLOW_SESSION_ID"
ENV_CLAUDE = "CLAUDE_SESSION_ID"


class LedgerError(ValueError):
    pass


def _path(state_dir) -> Path:
    return Path(state_dir) / LEDGER


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(now: datetime) -> str:
    return now.isoformat(timespec="seconds")


def _parse_at(value) -> datetime | None:
    """An `at` string as a naive-UTC datetime (aware input is normalised, so
    mixed-zone ledger lines still compare cleanly)."""
    try:
        dt = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _norm_now(now: datetime | None) -> datetime:
    now = now or _utcnow()
    return now.astimezone(timezone.utc).replace(tzinfo=None) if now.tzinfo else now


def _append(state_dir, record: dict) -> dict:
    from agentflow_loop import ledgers
    return ledgers.append_path(_path(state_dir), "sessions", record) or record


def _records(state_dir) -> list[dict]:
    try:
        lines = _path(state_dir).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and rec.get("session_id"):
            out.append(rec)
    return out


def sessions(state_dir) -> dict[str, dict]:
    """{session_id: folded record} - the begin fields, latest `beat`, `ended` /
    `reason` once an end landed, `recovered` / `recovered_by` once recovery ran.
    Unreadable lines are skipped; an end or recovered with no begin still folds."""
    out: dict[str, dict] = {}
    for rec in _records(state_dir):
        slot = out.setdefault(str(rec["session_id"]), {"session_id": str(rec["session_id"])})
        event = rec.get("event")
        if event == "end":
            slot.update(ended=rec.get("at"), reason=rec.get("reason", ""))
        elif event == "recovered":
            slot.update(recovered=rec.get("at"), recovered_by=rec.get("by", ""),
                        recovered_results=rec.get("results") or [])
        elif event == "beat":
            slot["beat"] = rec.get("at")
        else:
            slot.update({k: v for k, v in rec.items() if k != "event"})
            slot["began"] = slot.get("began") or rec.get("at")
    return out


def _last_seen(rec: dict) -> datetime | None:
    stamps = [_parse_at(rec.get(k)) for k in ("began", "beat", "at")]
    stamps = [s for s in stamps if s is not None]
    return max(stamps) if stamps else None


def dead_after_minutes(settings) -> float:
    """[sessions] dead_after_min (default DEAD_AFTER_MIN); an unreadable or
    non-positive value falls back to the default rather than gating death."""
    try:
        value = float(getattr(settings, "sessions", {}).get("dead_after_min", DEAD_AFTER_MIN))
    except (TypeError, ValueError, AttributeError):
        return DEAD_AFTER_MIN
    return value if value > 0 else DEAD_AFTER_MIN


# ---- identity ----------------------------------------------------------------

def _pointer(state_dir) -> dict:
    try:
        rec = json.loads((Path(state_dir) / POINTER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return rec if isinstance(rec, dict) else {}


def _write_pointer(state_dir, session_id: str, cwd: str, now: datetime) -> None:
    try:
        path = Path(state_dir) / POINTER
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"session_id": session_id, "cwd": str(cwd or ""),
                                    "at": _iso(now)}), encoding="utf-8")
    except OSError:
        pass


def resolve_session_id(state_dir, *, env: dict | None = None, cwd: str | None = None) -> str:
    """This process's session id: AGENTFLOW_SESSION_ID (the explicit override),
    then CLAUDE_SESSION_ID (the Claude Code id), then the pointer a minted
    `begin` left - used only when it was written from this same cwd and its
    session is not ended. "" when nothing can name a session."""
    env = os.environ if env is None else env
    sid = str(env.get(ENV_SESSION) or env.get(ENV_CLAUDE) or "").strip()
    if sid:
        return sid
    ptr = _pointer(state_dir)
    sid = str(ptr.get("session_id") or "")
    if not sid:
        return ""
    if cwd and ptr.get("cwd") and Path(ptr["cwd"]) != Path(cwd):
        return ""
    if sessions(state_dir).get(sid, {}).get("ended"):
        return ""                       # an ended id is never resurrected
    return sid


# ---- writes ------------------------------------------------------------------

def begin(state_dir, *, actor: str, install: str, session_id: str | None = None,
          cwd: str | None = None, host: str | None = None, pid: int | None = None,
          cursor: str = "", env: dict | None = None,
          proc_started=None, now: datetime | None = None) -> dict:
    """Register a session. The pid anchor is the CALLER's parent process - the
    harness (or shell) that ran `agentflow session begin` - because this CLI's
    own pid exits with the call. `pid_started_at` is runner._proc_started's
    creation time: the same pid-reuse guard record_alive applies."""
    from directive_queue_mcp import ids, runner
    env = os.environ if env is None else env
    now = now or _utcnow()
    sid = str(session_id or env.get(ENV_SESSION) or env.get(ENV_CLAUDE) or ids.new_id())
    cwd = str(cwd if cwd is not None else os.getcwd())
    if pid is None:
        pid = os.getppid()
    if proc_started is None:
        proc_started = runner._proc_started(pid) if pid else None
    rec = {"event": "begin", "session_id": sid, "actor": str(actor),
           "install": str(install), "pid": int(pid or 0),
           "pid_started_at": proc_started, "cwd": cwd,
           "host": host if host is not None else socket.gethostname(),
           "at": _iso(now)}
    if cursor:
        rec["cursor"] = str(cursor)
    _append(state_dir, rec)
    # The pointer is for callers that inherit no session env at all (a plain
    # `agentflow session end` in this cwd): whenever the env carried no id,
    # remember which session this cwd belongs to - whether the id was minted
    # here or arrived explicitly (the news hook's implicit begin, say).
    if not (env.get(ENV_SESSION) or env.get(ENV_CLAUDE)):
        _write_pointer(state_dir, sid, cwd, now)
    return rec


def beat(state_dir, session_id: str | None = None, *, actor: str = "",
         install: str = "", cwd: str | None = None, pid: int | None = None,
         host: str | None = None, env: dict | None = None,
         now: datetime | None = None) -> dict | None:
    """A session heartbeat; the session's first touch becomes its `begin`
    (implicit registration is the point - a session that never ran `session
    begin` still gets a recoverable record). An ended id is never revived.
    None when no session id can be resolved."""
    now = now or _utcnow()
    sid = str(session_id or "") or resolve_session_id(state_dir, env=env, cwd=cwd)
    if not sid:
        return None
    rec = sessions(state_dir).get(sid)
    if rec is None or "began" not in rec:
        if rec is not None and rec.get("ended"):
            return None
        return begin(state_dir, session_id=sid, actor=actor, install=install,
                     cwd=cwd, pid=pid, host=host, env=env or {}, now=now)
    if rec.get("ended"):
        return None
    return _append(state_dir, {"event": "beat", "session_id": sid, "at": _iso(now)})


def end(state_dir, session_id: str | None = None, *, reason: str = "",
        env: dict | None = None, cwd: str | None = None,
        now: datetime | None = None) -> dict | None:
    """The session-end record. Written even for a session that never began - a
    bare `end` still folds, so a later `state()` reads `ended`. None when no
    session id can be resolved."""
    sid = str(session_id or "") or resolve_session_id(state_dir, env=env, cwd=cwd)
    if not sid:
        return None
    return _append(state_dir, {"event": "end", "session_id": sid,
                               "at": _iso(now or _utcnow()), "reason": str(reason or "")})


def record_recovered(state_dir, session_id: str, *, by: str, results=None,
                     now: datetime | None = None) -> dict:
    """The tombstone predecessors() honours: once written, the session is never
    planned for recovery again."""
    return _append(state_dir, {"event": "recovered", "session_id": str(session_id),
                               "by": str(by or ""), "at": _iso(now or _utcnow()),
                               "results": list(results or [])})


# ---- reads -------------------------------------------------------------------

def _pid_status(rec: dict, pid_alive, now: datetime) -> bool | None:
    """None: no pid record (the session is `unknown`). True: the pid is alive
    and provably the recorded process (or young enough to trust unverified).
    False: dead, or a pid that is alive but is not the recorded process."""
    try:
        pid = int(rec.get("pid") or 0)
    except (TypeError, ValueError):
        pid = 0
    if pid <= 0:
        return None
    started = rec.get("pid_started_at")
    if pid_alive(pid, started):
        if started is not None:
            return True
        # runner.record_alive's bound for records that predate start times: a
        # live pid older than UNVERIFIED_MAX_HOURS is a reuse, not the session.
        from directive_queue_mcp import runner
        began = _parse_at(rec.get("began") or rec.get("at"))
        return began is not None and now - began < timedelta(hours=runner.UNVERIFIED_MAX_HOURS)
    return False


def _state_of(rec: dict, *, now: datetime, pid_alive, dead_after_min: float) -> str:
    """live | ended | dead | unknown, per the confirmed-dead rule in the module
    docstring. `dead` needs a dead-or-reused pid AND a stale heartbeat."""
    if rec.get("ended"):
        return "ended"
    if "began" not in rec and "beat" not in rec:
        return "unknown"
    ok = _pid_status(rec, pid_alive, now)
    if ok is None:
        return "unknown"
    if ok:
        return "live"
    last = _last_seen(rec)
    if last is None:
        return "unknown"
    if now - last < timedelta(minutes=dead_after_min):
        # A recent beat is itself a sign of life: the pid may be wrong (reused
        # or recorded against a short-lived caller), so hold at live until the
        # heartbeat also goes quiet for DEAD_AFTER_MIN.
        return "live"
    return "dead"


def state(state_dir, session_id: str, *, now: datetime | None = None,
          pid_alive=None, dead_after_min: float = DEAD_AFTER_MIN) -> str:
    from directive_queue_mcp import runner
    rec = sessions(state_dir).get(str(session_id))
    if rec is None:
        return "unknown"
    return _state_of(rec, now=_norm_now(now), pid_alive=pid_alive or runner.pid_alive,
                     dead_after_min=dead_after_min)


def predecessors(state_dir, actor: str, install: str, *, cwd=None, exclude=None,
                 now: datetime | None = None, pid_alive=None,
                 dead_after_min: float = DEAD_AFTER_MIN) -> list[dict]:
    """This actor+install's confirmed-dead sessions, oldest began first. Never
    a live session, never the caller's own (pass it in `exclude`), never one a
    `recovered` record already names. Actor/install matching is exact - a
    session is never recovered across either boundary."""
    from directive_queue_mcp import runner
    probe = pid_alive or runner.pid_alive
    now = _norm_now(now)
    excluded = {str(s) for s in (exclude or ())}
    want_cwd = Path(cwd) if cwd else None
    out = []
    for sid, rec in sessions(state_dir).items():
        if sid in excluded or rec.get("recovered"):
            continue
        if str(rec.get("actor") or "") != str(actor) \
                or str(rec.get("install") or "") != str(install):
            continue
        if want_cwd is not None:
            try:
                if Path(str(rec.get("cwd") or "")) != want_cwd:
                    continue
            except (OSError, ValueError):
                continue
        if _state_of(rec, now=now, pid_alive=probe, dead_after_min=dead_after_min) == "dead":
            out.append(rec)
    return sorted(out, key=lambda r: str(r.get("began") or ""))


def doctor_checks(settings, *, now: datetime | None = None, pid_alive=None,
                  stale_hours: float = 24.0) -> list[tuple[bool, str]]:
    """The `sessions:` doctor rows: live / dead-awaiting-recovery / unknown /
    ended counts, plus one warning per dead-unrecovered session quiet for more
    than `stale_hours` (the case a `session recover` run exists to clear)."""
    after = dead_after_minutes(settings)
    now_dt = _norm_now(now)
    counts = {"live": 0, "dead": 0, "unknown": 0, "ended": 0}
    stale = []
    for rec in sessions(settings.state_dir).values():
        st = _state_of(rec, now=now_dt,
                       pid_alive=pid_alive or _default_pid_alive(), dead_after_min=after)
        counts[st] += 1
        if st == "dead" and not rec.get("recovered"):
            last = _last_seen(rec)
            quiet_h = ((now_dt - last).total_seconds() / 3600) if last else None
            if quiet_h is None or quiet_h > stale_hours:
                stale.append((rec["session_id"], quiet_h))
    out = [(True, f"sessions: {counts['live']} live, {counts['dead']} dead awaiting "
                  f"recovery, {counts['unknown']} unknown, {counts['ended']} ended")]
    for sid, quiet_h in stale:
        age = f"{int(quiet_h)}h" if quiet_h is not None else "an unmeasured age"
        out.append((False, f"sessions: {sid} dead {age}, unrecovered - "
                           "run `agentflow session recover --apply`"))
    return out


def _default_pid_alive():
    from directive_queue_mcp import runner
    return runner.pid_alive
