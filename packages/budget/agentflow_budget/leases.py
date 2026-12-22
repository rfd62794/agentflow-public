"""<state_dir>/agent-leases.json - one entry per live Claude subagent, plus pending
spawns not yet confirmed by SubagentStart. Spec: docs/superpowers/specs/
2026-09-25-dynamic-agent-allowance.md section 3.2, and the "Design consequence" in
this directive's own brief:

agent-gate (PreToolUse) records a PENDING spawn {session_id, parent, parent_depth,
model, ts}. agent-start (SubagentStart) turns the OLDEST pending spawn of the SAME
session_id into a lease keyed by the child's agent_id (depth = parent_depth + 1).
agent-release (SubagentStop) removes the lease by agent_id. Pending entries older
than PENDING_TTL_MINUTES and leases older than lease_ttl_minutes are dropped on
every read - a crashed child or a lost SubagentStart must never hold a slot forever.

Per_Directive_Cost_Directive.md (2026-09-26): `work_id` is an optional tag threaded
through pending -> lease -> release, backward compatible (every existing caller that
omits it behaves exactly as before - None throughout). A controller spawning a subagent
FOR a directive (a review, a fix, an audit) passes its slug as work_id; on release, a
tagged lease is appended to <state_dir>/subagent-tags.jsonl (a sibling of
agent-leases.json) so `agentflow report cost` can count subagents per directive after
the lease itself has expired - leases are transient and this file is the only place that
history survives."""

from __future__ import annotations

import json
import os
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

_REPLACE_RETRIES = 5
_REPLACE_BACKOFF_S = 0.05   # same constants as agentflow_budget.store, for the same reason:
                            # concurrent hook invocations racing os.replace on Windows

PENDING_TTL_MINUTES = 2
DEFAULT_LEASE_TTL_MINUTES = 60


def _load(path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _save(path, data: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".agent-leases-", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=1, sort_keys=True)
    for attempt in range(_REPLACE_RETRIES):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == _REPLACE_RETRIES - 1:
                raise
            time.sleep(_REPLACE_BACKOFF_S * (attempt + 1))


def _parse(ts) -> datetime | None:
    try:
        return datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return None


def read(path, now: datetime, lease_ttl_minutes: float = DEFAULT_LEASE_TTL_MINUTES) -> dict:
    """{"pending": [...], "leases": {id: {...}}} with stale entries dropped. Never
    writes back - a read-only view; callers that mutate call add_pending/start/release,
    which re-read, mutate, and save under the same staleness rule."""
    data = _load(path)
    pending = [p for p in (data.get("pending") or []) if isinstance(p, dict)
              and (ts := _parse(p.get("ts"))) is not None
              and now - ts < timedelta(minutes=PENDING_TTL_MINUTES)]
    leases = {k: v for k, v in (data.get("leases") or {}).items() if isinstance(v, dict)
             and (ts := _parse(v.get("started"))) is not None
             and now - ts < timedelta(minutes=lease_ttl_minutes)}
    return {"pending": pending, "leases": leases}


def prune(path, now: datetime, lease_ttl_minutes: float = DEFAULT_LEASE_TTL_MINUTES) -> dict:
    """Drop expired pending spawns and leases from the FILE, not just the read
    view: read() hides stale entries but nothing ever writes the filtered view
    back, so a dead child's lease sits in agent-leases.json forever (the
    janitor's 'leases' kind, D3). Returns {"dropped_pending": n,
    "dropped_leases": n}; a missing or empty file is a no-op."""
    data = _load(path)
    if not data:
        return {"dropped_pending": 0, "dropped_leases": 0}
    raw_pending = [p for p in (data.get("pending") or []) if isinstance(p, dict)]
    raw_leases = {k: v for k, v in (data.get("leases") or {}).items() if isinstance(v, dict)}
    live = read(path, now, lease_ttl_minutes)
    out = {"dropped_pending": len(raw_pending) - len(live["pending"]),
           "dropped_leases": len(raw_leases) - len(live["leases"])}
    if not out["dropped_pending"] and not out["dropped_leases"]:
        return out
    data["pending"], data["leases"] = live["pending"], live["leases"]
    _save(path, data)
    return out


def counts(leases: dict) -> dict:
    """{"sonnet": n, "haiku": n} of live leases, any depth - what allowance.compute
    subtracts from the curve."""
    out = {"sonnet": 0, "haiku": 0}
    for lease in leases.values():
        model = lease.get("model")
        if model in out:
            out[model] += 1
    return out


def caller_lease(leases: dict, agent_id: str | None) -> dict | None:
    """None for the controller (no agent_id - the PreToolUse payload never carries
    one at top level) or for an agent_id with no matching lease (stale/lost -
    agent_gate must treat this as an unknown caller, never as the controller)."""
    if not agent_id:
        return None
    return leases.get(agent_id)


def add_pending(path, now: datetime, *, session_id: str, parent: str, parent_depth: int,
               model: str, work_id: str | None = None) -> None:
    data = _load(path)
    pending = [p for p in (data.get("pending") or []) if isinstance(p, dict)]
    pending.append({"session_id": session_id, "parent": parent, "parent_depth": parent_depth,
                    "model": model, "ts": now.isoformat(), "work_id": work_id})
    data["pending"] = pending
    _save(path, data)


def start(path, now: datetime, *, session_id: str, agent_id: str, agent_type: str) -> dict | None:
    """The oldest pending spawn for this session_id becomes a lease keyed by agent_id.
    No match (stale pending already dropped by a read, or a lost agent-gate call) ->
    None; this must never deny anything - agent-gate already allowed the spawn, this
    call only starts tracking it. Callers still write the lease optimistically even
    without a pending match is wrong - return None and let the caller decide (this
    directive's agent_gate.py logs and exits 0 either way, see 3.4)."""
    data = _load(path)
    pending = [p for p in (data.get("pending") or []) if isinstance(p, dict)]
    oldest = None
    for p in pending:
        if p.get("session_id") == session_id and (oldest is None or p["ts"] < oldest["ts"]):
            oldest = p
    if oldest is None:
        return None
    pending.remove(oldest)
    leases = data.get("leases") or {}
    lease = {"id": agent_id, "parent": oldest["parent"], "depth": oldest["parent_depth"] + 1,
             "model": oldest["model"], "session": session_id, "started": now.isoformat(),
             "label": agent_type, "work_id": oldest.get("work_id")}
    leases[agent_id] = lease
    data["pending"], data["leases"] = pending, leases
    _save(path, data)
    return lease


#: agent-leases.json's sibling: one line per tagged lease, written when it is released -
#: leases themselves are transient (TTL'd, popped on release), so this is the only place a
#: directive's subagent count survives past the lease's own lifetime.
TAGS_FILENAME = "subagent-tags.jsonl"


def tags_path(leases_path) -> Path:
    return Path(leases_path).parent / TAGS_FILENAME


def release(path, agent_id: str, *, now: datetime | None = None) -> None:
    """Drop the lease. A tagged one (work_id set) is appended to tags_path first - best
    effort, same as every other ledger write in this repo: an unwritable tags file must
    never stop the release itself."""
    data = _load(path)
    leases = data.get("leases") or {}
    lease = leases.pop(agent_id, None)
    if lease is None:
        return
    data["leases"] = leases
    _save(path, data)
    work_id = lease.get("work_id")
    if not work_id:
        return
    try:
        record = {"work_id": work_id, "model": lease.get("model"), "depth": lease.get("depth"),
                 "parent": lease.get("parent"), "session": lease.get("session"),
                 "label": lease.get("label"), "started": lease.get("started"),
                 "ended": (now or datetime.now()).isoformat()}
        tp = tags_path(path)
        tp.parent.mkdir(parents=True, exist_ok=True)
        with open(tp, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
    except OSError:
        pass


def read_tags(leases_path) -> list[dict]:
    """Every released tagged lease, oldest first. Missing/unreadable file -> []."""
    try:
        text = tags_path(leases_path).read_text(encoding="utf-8")
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out
