"""Agent ids: every agent - root or child, on any install - gets a unique id before it starts.

docs/notes/2026-09-24-agent-ids-parent-child.md (Robert: "How does each child/parent receive a
Unique Identifier?"). The agent-totals lineage resolves parents after the fact from transcripts
("inferred"); an id minted at spawn and handed to the child makes the link "linked" instead.

- `new_id()`: a ULID - 26 chars, Crockford base32, time-sortable, no coordination needed;
  monotonic within one process even inside the same millisecond.
- The four variables a child inherits: AGENTFLOW_AGENT_ID, AGENTFLOW_PARENT_ID,
  AGENTFLOW_WORK_ID, AGENTFLOW_ACTOR. `current()` reads them (a process that finds none is a
  root); `child_env()` makes them for a spawn - the parent is the spawner, the work id is
  inherited unless the spawn starts new work.
- `<state_dir>/agents.jsonl`: one append-only line at spawn and one at end - the join key the
  rollup, the mailbox and usage rows can use instead of guessing.
- Display form for people and logs: `<actor>:<last 6 of the ulid>` (devin-laptop:7K3QZP).
"""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

ENV_ID = "AGENTFLOW_AGENT_ID"
ENV_PARENT = "AGENTFLOW_PARENT_ID"
ENV_WORK = "AGENTFLOW_WORK_ID"
ENV_ACTOR = "AGENTFLOW_ACTOR"
REGISTRY = "agents.jsonl"

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
ULID_RE = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")
_lock = threading.Lock()
_last = (0, 0)                                   # (ms, random) of the last id this process made


def _encode(value: int, length: int) -> str:
    out = []
    for _ in range(length):
        out.append(_CROCKFORD[value & 31])
        value >>= 5
    return "".join(reversed(out))


def new_id(now_ms: int | None = None) -> str:
    """A ULID: 48-bit millisecond time + 80 random bits. Two ids made in the same
    millisecond by this process increment the random part, so ids always sort in the order
    they were made."""
    global _last
    ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    with _lock:
        last_ms, last_rand = _last
        if ms <= last_ms:
            ms, rand = last_ms, last_rand + 1
            if rand >= 1 << 80:                  # 2**80 ids in one ms: wait for the clock
                ms, rand = last_ms + 1, secrets.randbits(80)
        else:
            rand = secrets.randbits(80)
        _last = (ms, rand)
    return _encode(ms, 10) + _encode(rand, 16)


def id_time(agent_id: str) -> datetime:
    """When a ULID was minted (UTC)."""
    ms = 0
    for ch in agent_id[:10]:
        ms = (ms << 5) | _CROCKFORD.index(ch)
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


def short(agent_id: str, actor: str = "") -> str:
    """The last 6 characters of agent_id, prefixed with "<actor>:" when actor is given."""
    tail = (agent_id or "")[-6:]
    return f"{actor}:{tail}" if actor else tail


@dataclass(frozen=True)
class Agent:
    """One agent's identity: its id, parent id, work id and actor. An empty parent_id is a root."""
    id: str
    parent_id: str = ""
    work_id: str = ""
    actor: str = ""

    @property
    def is_root(self) -> bool:
        """True when parent_id is empty."""
        return not self.parent_id

    @property
    def display(self) -> str:
        """The short form of this agent, as returned by short(id, actor)."""
        return short(self.id, self.actor)


def current(env: dict | None = None, *, actor: str = "", work_id: str = "") -> Agent:
    """This process's identity: the inherited one when a spawner set it, else a fresh root
    (the caller records it). A malformed inherited id is not trusted - a fresh root is made."""
    env = os.environ if env is None else env
    got = env.get(ENV_ID, "")
    if ULID_RE.match(got):
        return Agent(got, env.get(ENV_PARENT, ""), env.get(ENV_WORK, "") or work_id,
                     env.get(ENV_ACTOR, "") or actor)
    return Agent(new_id(), "", work_id, actor)


def child_env(parent: Agent, *, actor: str, work_id: str | None = None,
              child_id: str | None = None) -> dict[str, str]:
    """The four variables for a spawn: a new id, the spawner as parent, the parent's work id
    unless this spawn starts new work, and the child's own actor."""
    return {ENV_ID: child_id or new_id(), ENV_PARENT: parent.id,
            ENV_WORK: parent.work_id if work_id is None else work_id, ENV_ACTOR: actor}


def as_agent(env: dict[str, str]) -> Agent:
    """Build an Agent from the AGENTFLOW_* variables in env. Raises KeyError if the id is absent."""
    return Agent(env[ENV_ID], env.get(ENV_PARENT, ""), env.get(ENV_WORK, ""), env.get(ENV_ACTOR, ""))


# ---- the registry --------------------------------------------------------------------------

def _append(state_dir: Path, record: dict) -> None:
    path = Path(state_dir) / REGISTRY
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True) + "\n")


def record_spawn(state_dir: Path, agent: Agent, *, kind: str = "", model: str = "",
                 install: str = "", now: datetime | None = None) -> None:
    """Append a "spawn" line for agent with its kind, model, install and time (default: now, UTC)
    to <state_dir>/agents.jsonl."""
    now = now or datetime.now(timezone.utc)
    _append(state_dir, {**asdict(agent), "event": "spawn", "kind": kind, "model": model,
                        "install": install, "at": now.isoformat(timespec="seconds")})


def record_end(state_dir: Path, agent_id: str, *, exit: str = "", now: datetime | None = None) -> None:
    """Append an "end" line for agent_id with its exit value and time (default: now, UTC) to
    <state_dir>/agents.jsonl."""
    now = now or datetime.now(timezone.utc)
    _append(state_dir, {"id": agent_id, "event": "end", "exit": exit,
                        "at": now.isoformat(timespec="seconds")})


def registry(state_dir: Path) -> dict[str, dict]:
    """{agent_id: its spawn record, plus "ended"/"exit" once it ended}. Unreadable lines
    are skipped; an end with no spawn is kept as a bare record."""
    out: dict[str, dict] = {}
    try:
        lines = (Path(state_dir) / REGISTRY).read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict) or not rec.get("id"):
            continue
        if rec.get("event") == "end":
            out.setdefault(rec["id"], {"id": rec["id"]}).update(ended=rec.get("at"),
                                                                exit=rec.get("exit", ""))
        else:
            out.setdefault(rec["id"], {}).update({k: v for k, v in rec.items() if k != "event"})
    return out


def tree(state_dir: Path, work_id: str) -> list[dict]:
    """Every registered agent of one work tree, oldest first."""
    rows = [r for r in registry(state_dir).values() if r.get("work_id") == work_id]
    return sorted(rows, key=lambda r: r.get("id", ""))
