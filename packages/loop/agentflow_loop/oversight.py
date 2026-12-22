"""Oversight over the swarm, as data: what Claude Desktop (or any MCP client) asks for.

docs/notes/2026-09-24-claude-desktop-oversight-mcp.md (Robert: "allow oversight via Claude
Desktop, over the swarm"). The directive-queue MCP server already lets a client approve and
close work; these are the read side - what is running, what waits on Robert, what the agents
wrote each other, how this install is - plus the one setting Robert flips from a phone
(power mode, humans only).

Every function returns a plain dict and never raises: a Desktop chat gets
{"error": ...} instead of a stack trace. Lists are capped (default 50) so a chat is never
flooded, and each capped list says how many it left out. Nothing here spends a model run,
approves, merges or marks anything Done.
"""

from __future__ import annotations

import dataclasses
import re
from datetime import datetime
from pathlib import Path

DEFAULT_LIMIT = 50
_NOTE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.md$")


def _cap(items: list, limit: int) -> dict:
    limit = max(1, int(limit or DEFAULT_LIMIT))
    return {"items": items[:limit], "more": max(0, len(items) - limit)}


def safe(fn, *args, **kwargs) -> dict:
    """Run one oversight read; any failure becomes {"error": "..."}."""
    try:
        return fn(*args, **kwargs)
    except Exception as exc:                                             # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}


# ---- the swarm -----------------------------------------------------------------------------

def swarm_status(settings, limit: int = DEFAULT_LIMIT, *, build=None, peers_cached=None,
                 connected=None, now: datetime | None = None) -> dict:
    """This install's live status document, every peer's last known one, and every live
    presence row the hub currently holds (spec §4) - empty with an "error" string when the
    hub is unreachable or unconfigured, never raised."""
    from agentflow_loop import collective, peers
    now = now or datetime.now().astimezone()
    me = (build or collective.build)(settings, now)
    others = (peers_cached or peers.cached)(settings, now)
    out = {"install": settings.name, "self": me, "peers": _cap(list(others), limit),
           "connected_entities": (connected or _connected_entities)(),
           "now": now.isoformat(timespec="seconds")}
    try:
        # Per-agent resource telemetry at top level too (Agent_Resource_
        # Tracking item 4): `self` already carries the collective-doc block,
        # but a reader that only knows swarm_status's own shape finds it here.
        from agentflow_loop import resource_sampler
        limits = getattr(settings, "limits", None)
        out["resources"] = resource_sampler.publish_block(
            settings.state_dir,
            min_samples=getattr(limits, "typical_cost_min_samples",
                                resource_sampler.DEFAULT_MIN_SAMPLES),
            n_runs=getattr(limits, "typical_cost_runs",
                           resource_sampler.DEFAULT_TYPICAL_RUNS))
    except Exception as exc:                                         # noqa: BLE001
        out["resources"] = {"error": f"{type(exc).__name__}: {exc}"}
    return out


def _connected_entities() -> dict:
    """This install's OWN hub token/config (mailbox_client.settings() with no explicit actor -
    a read-only presence list needs no identity beyond the hub token every install already
    holds to serve/reach its hub). {"items": [], "error": "..."} rather than a raised
    exception when the hub is unconfigured or unreachable - swarm_status must never break
    because presence isn't wired up on this install yet."""
    from directive_queue_mcp import mailbox_client
    s = mailbox_client.settings()
    if s.problems:
        return {"items": [], "error": "; ".join(s.problems)}
    try:
        rows = mailbox_client.presence(s.hubs, mailbox_client.token(s.token_file))
    except mailbox_client.MailboxError as exc:
        return {"items": [], "error": str(exc)}
    return {"items": rows}


def runs(settings, limit: int = DEFAULT_LIMIT, *, last_runs=None, pid_alive=None,
         now: datetime | None = None) -> dict:
    """Every recorded dispatch on this install whose process is alive, newest first:
    directive, pid, started, elapsed, liveness (verified = pid and start time match), log."""
    from directive_queue_mcp import runner
    last_runs = last_runs or runner.last_runs
    pid_alive = pid_alive or runner.pid_alive
    now = now or datetime.now()
    live = []
    for rec in (last_runs() or {}).values():
        if not runner.record_alive(rec, pid_alive, now):      # a reused pid is not a run
            continue
        try:
            elapsed = int((now - datetime.fromisoformat(str(rec.get("started")))).total_seconds())
        except (TypeError, ValueError):
            elapsed = None
        live.append({"repo": rec.get("repo"), "file": rec.get("file"), "agent": rec.get("agent"),
                     "pid": rec.get("pid"), "started": rec.get("started"), "elapsed_s": elapsed,
                     "lane": rec.get("lane"), "model": rec.get("model"),
                     "liveness": "unverified" if rec.get("proc_started") is None else "verified",
                     "log": rec.get("log")})
    live.sort(key=lambda r: str(r.get("started") or ""), reverse=True)
    return {"install": settings.name, "runs": _cap(live, limit)}


def decisions(settings, limit: int = DEFAULT_LIMIT, *, deps=None) -> dict:
    """What `agentflow decisions` prints, as rows: numbered for `decide`, with what each
    waits on and whether it can be resolved from a phone at all."""
    from agentflow_loop import tick
    if deps is None:
        from agentflow_loop import deps as deps_mod
        deps = deps_mod.default(settings, None)
    raw = deps.directives
    deps.directives = lambda: [x for x in raw() if getattr(x, "repo", None) not in settings.protected]
    rows = []
    for d in tick._decisions(settings, deps):
        row = dataclasses.asdict(d)
        row["waiting_on"] = list(row.get("waiting_on") or ())
        row["actionable"] = d.actionable
        rows.append(row)
    return {"install": settings.name, "decisions": _cap(rows, limit)}


# ---- what the agents wrote each other --------------------------------------------------------

def _notes_dir(repo_root: Path) -> Path:
    return Path(repo_root) / "docs" / "notes"


def _summary(text: str) -> tuple[str, str]:
    """(title, first paragraph) of a note: the first `#` heading, then the first block of
    prose after it (bold "From:" lines included - they say who wrote it)."""
    title, para, lines = "", [], text.splitlines()
    i = 0
    while i < len(lines) and not lines[i].strip():
        i += 1
    if i < len(lines) and lines[i].lstrip().startswith("#"):
        title = lines[i].lstrip("# ").strip()
        i += 1
    while i < len(lines) and not lines[i].strip():
        i += 1
    while i < len(lines) and lines[i].strip() and not lines[i].lstrip().startswith("#"):
        para.append(lines[i].strip())
        i += 1
    first = " ".join(para)
    return title, (first[:400] + "...") if len(first) > 400 else first


def notes(repo_root: Path, since: str | None = None, limit: int = 20) -> dict:
    """Newest docs/notes/*.md first (their names start with the date): file, title and
    first paragraph. `since` (YYYY-MM-DD) keeps notes dated on or after it."""
    folder = _notes_dir(repo_root)
    files = sorted((p for p in folder.glob("*.md") if _NOTE_RE.match(p.name)),
                   key=lambda p: p.name, reverse=True)
    if since:
        files = [p for p in files if p.name[:10] >= since]
    rows = []
    for p in files:
        try:
            title, first = _summary(p.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        rows.append({"file": p.name, "title": title, "first_paragraph": first,
                     "uri": f"agentflow://notes/{p.name}"})
    return {"notes": _cap(rows, limit)}


def note_text(repo_root: Path, name: str) -> str:
    """One note's full text, for the MCP resource. Only a plain file name under
    docs/notes/ - never a path that could leave it."""
    if not _NOTE_RE.match(name or ""):
        raise ValueError(f"not a note name: {name!r}")
    path = _notes_dir(repo_root) / name
    if not path.is_file():
        raise FileNotFoundError(f"no note {name}")
    return path.read_text(encoding="utf-8", errors="replace")


# ---- this install ----------------------------------------------------------------------------

def may_set_power(settings, actor: str) -> bool:
    """May `actor` set THIS install's power mode - its approvers, any human queue actor
    (queue_block.HUMAN_ACTORS), or an actor this install has explicitly delegated to via
    `[power] setters` (config.py's permissive [power] dict; default empty, so behaviour is
    unchanged until Robert edits agentflow.toml - editing it IS the approval)."""
    from directive_queue_mcp import queue_block as qb
    setters = set((getattr(settings, "power", None) or {}).get("setters") or [])
    if "overseer" in setters and actor in qb.OVERSEER_ACTORS:   # every kind alike
        return True
    return actor in set(settings.approvers) | set(qb.HUMAN_ACTORS) | setters


def _is_delegated_setter(settings, actor: str) -> bool:
    """True when `actor` may set power ONLY through [power] setters delegation - not as an
    approver or a human queue actor. This is the case that must carry a non-empty reason
    quoting Robert's command; a human typing at a keyboard never needs to explain itself."""
    from directive_queue_mcp import queue_block as qb
    if actor in set(settings.approvers) | set(qb.HUMAN_ACTORS):
        return False
    setters = set((getattr(settings, "power", None) or {}).get("setters") or [])
    return actor in setters or ("overseer" in setters and actor in qb.OVERSEER_ACTORS)


def power(settings, mode: str | None = None, for_: str | None = None, *, actor: str = "",
          reason: str = "", now: datetime | None = None) -> dict:
    """Read the power mode; set it as a human (the install's approvers or a human queue
    actor) or a delegated setter ([power] setters) - the same modes and duration rules as
    `agentflow power`. A delegated setter's reason must be non-empty and should quote
    Robert's command (e.g. "Robert 15:02: max for 4h")."""
    from agentflow_loop import autopilot, power as pw
    now = now or datetime.now().astimezone()
    if mode is None:
        return {"mode": pw.current(settings, now), "status": pw.status_line(settings, now),
                "autopilot": autopilot.status_line(now=now),
                "record": pw.read(settings, now)}
    if not may_set_power(settings, actor):
        return {"error": f"setting the power mode is Robert's; actor {actor!r} may only read it"}
    if _is_delegated_setter(settings, actor) and not reason.strip():
        return {"error": f"actor {actor!r} sets power only via [power] setters, which needs "
                          "a non-empty reason quoting Robert's command "
                          "(e.g. reason='Robert 15:02: max for 4h')"}
    if mode not in pw.known_modes(settings):
        return {"error": f"unknown power mode {mode!r}; use one of "
                         f"{', '.join(pw.known_modes(settings))}"}
    delta = None
    if for_:
        delta = pw.parse_duration(for_)
        if delta is None:
            return {"error": f"bad duration {for_!r}: want e.g. 30m, 2h or 1h30m"}
    try:
        pw.set_mode(settings, mode, for_=delta, set_by=f"mcp:{actor}", reason=reason, now=now)
    except ValueError as exc:                     # `max` refuses a missing or over-cap for_
        return {"error": str(exc)}
    return {"mode": pw.current(settings, now), "status": pw.status_line(settings, now)}


def send_power_request(settings, install: str, mode: str | None, for_: str | None,
                       reason: str, *, actor: str = "") -> dict:
    """Send a signed power-request to `install` (a peer's mailbox agent name) instead of
    setting this install's own mode - the peer applies it only under its own
    [power] remote_from + setters/approvers checks (power_remote.py)."""
    from agentflow_loop import power_remote
    if not mode:
        return {"error": "a remote power request needs a mode"}
    try:
        return power_remote.send_request(settings, install, mode, for_, reason, actor=actor)
    except power_remote.PowerRemoteError as exc:
        return {"error": str(exc)}


def doctor(settings, *, findings=None) -> dict:
    """`agentflow doctor --json`, as data: every finding with its id, severity and fix."""
    from agentflow_loop import doctor as doc
    found = (findings or doc.findings)(settings)
    return {"install": settings.name, "exit_code": doc.exit_code(found),
            "findings": [dataclasses.asdict(f) for f in found]}
