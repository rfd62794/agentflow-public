"""Re-pool a host-scoped Approved row when its deferred target stays dark or
full (Queue_Row_Rebalancer_Directive, Robert 2026-10-15): the `dispatch
deferred to <install>` note waits on that one install's tick forever - off,
wedged or full wedges the row with it. The host-scoped counterpart to
reassign_suggestions that acts: `moves` is the pure core, the rest the thin
I/O shell behind `[rebalance] enabled` + `dry_run`.
"""

import json
import math
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import NamedTuple

from agentflow_loop import balance, collective_peers, peer_health, peers, reassign_suggestions
from agentflow_loop.row_rebalancer_apply import apply_moves  # noqa: F401
from directive_queue_mcp import queue_block as qb, sandbox

#: The capability pool each family drains to. `antigravity-*` has none -
#: antigravity-any is not dispatchable - so a missing family moves nothing.
POOL_FOR = {"devin": "devin-any", "claude": "claude-review-any", "aider": "free-any"}

DEFER_RE = re.compile(r"dispatch deferred to ([A-Za-z0-9-]+)")
REBALANCED_MARK = "rebalanced: "
DEFAULT_AFTER_MINUTES = 30
MIN_AFTER_MINUTES = 1                      # never "move immediately"
MOVE_COOLDOWN = timedelta(hours=1)         # at most one move per row per hour
LEDGER_NAME = "row_rebalancer.json"


class Move(NamedTuple):
    """One re-pool decision; `note` is the status-log note the write carries."""
    repo: str
    file: str
    assigned_to: str
    pool: str
    install: str
    reason: str
    minutes: int

    @property
    def note(self) -> str:
        return (f"{REBALANCED_MARK}{self.assigned_to} -> {self.pool}, "
                f"{self.install} {self.reason} for {self.minutes} min")


def _get(row, name, default=None):
    if isinstance(row, dict):
        return row.get(name, default)
    return getattr(row, name, default)


def _deferred_to(row) -> str | None:
    """The install the LAST status-log line defers dispatch to, else None."""
    log = _get(row, "queue_log") or _get(row, "log") or ()
    match = DEFER_RE.search(str(log[-1])) if log else None
    return match.group(1) if match else None


def _machine_needs(needs) -> bool:
    """`## Sandbox needs` naming tailscale/live-config can only run where a
    human set it up - reassign_suggestions' own regex, by import. None is a
    read failure: never moved blind."""
    if needs is None:
        return True
    if isinstance(needs, str):
        text = needs
    else:
        rules = getattr(needs, "rules", needs) or ()
        text = " ".join(str(r) for r in (*rules, *(getattr(needs, "malformed", ()) or ())))
    return bool(reassign_suggestions._BLOCKED_NEED_RE.search(text))


def _blocked(entry, now) -> tuple[str, float] | None:
    """(reason, streak_minutes) when the install is bad and the streak is
    measured; headroom <= 0 is bad-now, None never a 0."""
    entry = entry if isinstance(entry, dict) else {}
    since, head = entry.get("stale_since"), entry.get("headroom")
    try:
        full = head is not None and float(head) <= 0
        minutes = (now - since).total_seconds() / 60.0 \
            if isinstance(since, datetime) else 0.0
    except (TypeError, ValueError):
        return None
    if (since is None and not full) or minutes <= 0:
        return None
    return (f"headroom {head}" if full else "stale"), minutes


def moves(rows, installs, now, cfg, history) -> list[Move]:
    """The rows re-poolable right now. A row moves only when ALL hold: status
    exactly Approved; its LAST log line defers dispatch to an install; its
    assignee is host-scoped to THAT install; the install's bad streak is past
    cfg["after_minutes"]; not moved in the last hour (history); not in
    cfg["pin"]; `## Sandbox needs` names no machine grant."""
    cfg = cfg or {}
    try:
        after = float(cfg.get("after_minutes"))
    except (TypeError, ValueError):
        after = DEFAULT_AFTER_MINUTES
    if not math.isfinite(after) or after <= 0:
        after = DEFAULT_AFTER_MINUTES          # invalid, 0 or negative: the default
    after = max(after, MIN_AFTER_MINUTES)
    try:
        pin = {str(x) for x in cfg.get("pin") or ()}
    except (TypeError, ValueError):
        return []                              # unreadable pin list: fail closed
    history, installs = history or {}, installs or {}
    out = []
    for row in rows or ():
        who = str(_get(row, "assigned_to") or "").strip()
        install = qb.HOST_SCOPED.get(who)
        if str(_get(row, "status") or _get(row, "queue_label") or "").strip() != "Approved" \
                or install is None or install != _deferred_to(row):
            continue
        pool = POOL_FOR.get(who.split("-", 1)[0])
        if pool is None or str(_get(row, "file", "")) in pin \
                or _machine_needs(_get(row, "needs")):
            continue
        last = history.get(f"{_get(row, 'repo', '')}/{_get(row, 'file', '')}")
        if isinstance(last, datetime):
            try:
                if now - last < MOVE_COOLDOWN:
                    continue
            except TypeError:
                continue                    # tz mix: do not guess the window
        blocked = _blocked(installs.get(install), now)
        if blocked is not None and blocked[1] > after:
            out.append(Move(str(_get(row, "repo", "")), str(_get(row, "file", "")),
                            who, pool, install, blocked[0], int(blocked[1])))
    return out


def _cfg(settings) -> dict:
    raw = getattr(settings, "rebalance", None)
    raw = raw if isinstance(raw, dict) else {}
    return {"enabled": raw.get("enabled") is True,
            "dry_run": raw.get("dry_run") is not False,
            "after_minutes": raw.get("after_minutes", DEFAULT_AFTER_MINUTES),
            "pin": [str(x) for x in raw.get("pin") or ()]}


def _dt(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value)).replace(tzinfo=None)
    except (TypeError, ValueError):
        return None


def _ledger_path(settings) -> Path:
    return Path(getattr(settings, "state_dir", ".")) / LEDGER_NAME


def _ledger_load(settings) -> dict:
    try:
        data = json.loads(_ledger_path(settings).read_text(encoding="utf-8"))
        bad = data.get("bad_since") if isinstance(data, dict) else None
        return dict(bad) if isinstance(bad, dict) else {}
    except (OSError, ValueError):
        return {}


def _ledger_save(settings, bad_since: dict) -> None:
    path = _ledger_path(settings)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"bad_since": bad_since}, indent=2) + "\n",
                       encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass                                            # advisory state only


def _local_headroom(settings, now) -> int | None:
    """This install's own agents_max - agents_running; None when unmeasurable."""
    try:
        return balance.headroom(balance.local_capacity(settings, now, balance.default_seams()))
    except Exception:                                    # noqa: BLE001
        return None


def _install_rows(settings, now, *, peers_entries=None) -> dict:
    """{install: {"stale_since": dt|None, "headroom": int|None}} plus the
    bad-since ledger update. Bad NOW = doc missing or past collective_peers'
    stale threshold, a peer_health outage, or headroom <= 0 (None is never 0);
    `stale_since` is the streak's start, kept across passes."""
    conf = getattr(settings, "collective", None) or {}
    stale_s = collective_peers._peer_stale_s(conf)
    if peers_entries is None:
        peers_entries = peers.cached(settings, now)
    by_name = {str(e.get("install") or ""): e
               for e in peers_entries or () if isinstance(e, dict)}
    ledger, out = _ledger_load(settings), {}
    health = {}                                          # {install: outage-since}
    try:
        from directive_queue_mcp import relay as fastpath
        entries = peer_health.PeerHealth(settings)._load()
        for spec in conf.get("peers") or []:
            url = fastpath.peer_url(spec) if isinstance(spec, dict) else None
            entry = entries.get(str(url).rstrip("/")) if url else None
            if isinstance(entry, dict) and entry.get("ok") is False:
                since = _dt(entry.get("since") or entry.get("at"))
                if since is not None:
                    health[str(spec.get("install") or spec.get("repo") or "")] = since
    except Exception:                                    # noqa: BLE001
        pass
    local = str(getattr(settings, "name", "") or "").strip().lower()
    for name in set(qb.HOST_SCOPED.values()):
        if local and name.lower() == local:
            # This install is running this very tick: never stale or dark, only
            # full by its own measured capacity.
            doc, head, age = None, _local_headroom(settings, now), None
            bad = head is not None and head <= 0
        else:
            doc = (by_name.get(name) or {}).get("doc")
            doc = doc if isinstance(doc, dict) else None
            head = balance.headroom((doc or {}).get("capacity") or {})
            age = peers._age_s(doc.get("updated_at"), now) if doc else None
            # Unknown (not a peer, fetch failed, no timestamp) is not blocked,
            # like a None headroom; only a measured outage, a measured stale
            # age or headroom <= 0 is bad.
            bad = ((age is not None and age > stale_s) or name in health
                   or (head is not None and head <= 0))
        if not bad:
            ledger.pop(name, None)
            out[name] = {"stale_since": None, "headroom": head}
            continue
        published = _dt(doc.get("updated_at")) if doc else None
        since = min(c for c in (health.get(name), _dt(ledger.get(name)), now,
                                published + timedelta(seconds=stale_s)
                                if published else None) if c is not None)
        ledger[name] = since.isoformat()
        out[name] = {"stale_since": since, "headroom": head}
    _ledger_save(settings, ledger)
    return out


_MISSING = object()


def _row_for(d) -> dict:
    """The core's row shape (needs = `## Sandbox needs` parse: attached wins,
    else the file's own; None on a read failure, never moved blind)."""
    needs = getattr(d, "needs", _MISSING)
    if needs is _MISSING:
        try:
            needs = sandbox.parse_needs(Path(getattr(d, "path", "")).read_text(
                encoding="utf-8", errors="replace"))
        except Exception:                                # noqa: BLE001
            needs = None
    path = getattr(d, "path", None)
    return {"repo": str(getattr(d, "repo", "") or ""),
            "file": str(getattr(d, "queue_name", None) or getattr(d, "file", None)
                        or getattr(path, "name", "") or ""),
            "assigned_to": getattr(d, "assigned_to", None),
            "status": getattr(d, "queue_label", None),
            "queue_log": tuple(getattr(d, "queue_log", ()) or ()),
            "needs": needs}


def _moved_history(rows) -> dict:
    """{repo/file: newest `rebalanced:` log stamp} - the per-hour guard."""
    def stamp(e):
        m = qb._LOG_TS_RE.match(str(e).lstrip("- "))
        try:
            return datetime.strptime(m.group(1), "%Y-%m-%d %H:%M") if m else None
        except ValueError:
            return None
    out = {}
    for row in rows or ():
        stamps = [s for s in (stamp(e) for e in _get(row, "queue_log") or ()
                              if REBALANCED_MARK in str(e)) if s is not None]
        if stamps:
            out[f"{_get(row, 'repo', '')}/{_get(row, 'file', '')}"] = max(stamps)
    return out


def _plan(settings, deps, now, peers_entries):
    """The move list a pass right now would produce."""
    rows = [_row_for(d) for d in deps.directives()
            if str(getattr(d, "queue_label", "") or "") == "Approved"]
    installs = _install_rows(settings, now, peers_entries=peers_entries)
    return moves(rows, installs, now, _cfg(settings), _moved_history(rows))


def tick_pass(settings, deps, now, *, peers_entries=None, set_status=None,
              log=None) -> dict:
    """One rebalancer beat; dry_run logs `would rebalance` lines, live applies
    through deps.set_status - nothing unless [rebalance] enabled."""
    cfg = _cfg(settings)
    none = {"moved": [], "would_move": [], "errors": []}
    if not cfg["enabled"]:
        return none
    if log is None:
        from agentflow_loop.pulse_steps import _log as _slog
        log = lambda line: _slog(settings, line)         # noqa: E731
    try:
        found = _plan(settings, deps, now, peers_entries)
    except Exception as exc:                            # noqa: BLE001
        log(f"rebalance: queue or peer read failed: {exc}")
        return {**none, "errors": [str(exc)]}
    if cfg["dry_run"]:
        for m in found:
            log(f"would rebalance {m.repo}/{m.file}: {m.note}")
        return {**none, "would_move": [f"{m.repo}/{m.file}" for m in found]}
    writer = set_status or getattr(deps, "set_status", None)
    if writer is None:
        log("rebalance: no set_status seam; skipping live pass")
        return {"moved": [], "would_move": [], "errors": ["no set_status seam"]}
    moved, errors = apply_moves(found, writer, log)
    return {"moved": moved, "would_move": [], "errors": errors}


def doctor_checks(settings, *, deps=None, now=None, peers_entries=None) -> list:
    """`agentflow doctor`'s rebalance row: what a pass now would move."""
    if not _cfg(settings)["enabled"]:
        return [(True, "rebalance: off")]
    now = now or datetime.now()
    if deps is None:
        from agentflow_loop import deps as deps_mod
        deps = deps_mod.default(settings, None)
    found = _plan(settings, deps, now, peers_entries)
    return [(True, f"rebalance: {len(found)} rows would move")]
