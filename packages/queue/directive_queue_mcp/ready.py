"""`queue ready`: which Queued/Approved rows a session can pick up right now.

OSS_Queue_Ready_View_And_Atomic_Claim. Every input already existed - the
dispatch gates (dispatch_gates.explain), the same-install lease, the peers'
live views, the `interactive claim:` marker and the dispatcher's priority
order - but no one answer said "this is claimable now", so a session read
`queue waves`, the queue and the claim state by hand. This module is that one
answer, and nothing more: it adds no gate, no store and no ledger, and the
markdown queue block stays the only source of truth.

A row is ready when its status is Queued or Approved, no live claim covers it
(a same-install lease, a peer's live view, an interactive-claim marker on its
newest log entry) and dispatch_gates.explain(quiet=True) finds no hold - the
very function `_dispatch` runs, so the view cannot drift from the dispatcher.
Ready rows come in priority.dispatch_key order (the tick's own sort); every
other Queued/Approved row is listed as held with its first hold, so the view
never hides work.

Read-only by construction: explain's quiet mode (no fetch, no exclusion
record, no overlap log line), a lease *peek* (relay.claims, GET /claims - no
lease taken or renewed) and one relay.peer_views read for the whole repo. A
protected or install-excluded repo answers nothing at all.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any

from directive_queue_mcp import (
    config,
    dispatch_gates,
    priority,
    relay,
    repo_guard,
    scan_memo,
    service,
    store,
)
from directive_queue_mcp import queue_block as qb

CLAIMABLE = ("Queued", "Approved")


@dataclass(frozen=True)
class ReadyRow:
    """One claimable row and why it is claimable."""
    file: str                 # the queue name ('rebuild/Foo.md' for a subdir row)
    status: str
    assigned_to: str | None
    title: str
    band: str
    why: str


@dataclass(frozen=True)
class HeldRow:
    """One Queued/Approved row that is not claimable, with its first hold."""
    file: str
    status: str
    assigned_to: str | None
    gate: str
    reason: str
    fix_hint: str


@dataclass(frozen=True)
class View:
    repo: str
    ready: list[ReadyRow]
    held: list[HeldRow]
    infos: dict          # queue name -> DirectiveInfo, for --next
    off_limits: bool = False   # protected or excluded: print nothing

    def as_json(self) -> dict[str, Any]:
        return {"repo": self.repo,
                "ready": [asdict(r) for r in self.ready],
                "held": [asdict(h) for h in self.held]}


def _off_limits(repo: str) -> bool:
    """Protected or install-excluded: the view prints nothing for it (the same
    posture `queue waves` and overlap_hold.hold take). repo_guard.decide is the
    pure answer - no stderr line, no exclusion record."""
    protected = set(getattr(config, "PROTECTED_REPOS", ()) or ())
    try:
        protected |= set(config.protected_repos())
    except Exception:                                    # noqa: BLE001, S110
        pass
    if repo in protected:
        return True
    verdict = repo_guard.decide(repo, config.INSTALL_NAME, config.exclude_repos())
    return not verdict.allowed


def _leases() -> dict[str, dict]:
    """queue name (lower) -> live same-install lease, read without taking one.
    An unconfigured or unreachable endpoint knows no lease (fail-open, like
    every fast-path read)."""
    try:
        out = relay.claims()
    except Exception:                                                # noqa: BLE001
        return {}
    held: dict[str, dict] = {}
    for lease in out.get("claims") or ():
        if str(lease.get("kind") or "directive") != "directive":
            continue
        key = str(lease.get("key") or "").lower()
        if key:
            held[key] = lease
    return held


def _peer_views() -> dict:
    try:
        views, _down = relay.peer_views()
    except Exception:                                                # noqa: BLE001
        return {}
    return views if isinstance(views, dict) else {}


def _marker_claim(state) -> bool:
    """The newest status-log entry carries the interactive-claim marker. Only
    the newest entry counts: an old claim that was later requeued no longer
    covers the row (queue_block.interactive_claimed reads the newest
    -> In progress entry, which a requeue does not replace)."""
    log = tuple(getattr(state, "log", ()) or ())
    return bool(log) and qb.INTERACTIVE_CLAIM_PREFIX in str(log[-1])


def _claim_hold(info, state, leases: dict, views: dict) -> tuple[str, str] | None:
    """(reason, fix hint) when a live claim covers the row, else None."""
    lease = leases.get(info.queue_name.lower()) or leases.get(info.path.name.lower())
    if lease is not None:
        reason = (f"{info.queue_name} is leased on this install by "
                  f"{lease.get('holder') or 'another actor'}")
        return reason, "wait for the holder to finish or its lease to expire"
    peer = service._peer_view_conflict(info, views)
    if peer:
        return peer, "a peer install is working it; fetch and re-read"
    if _marker_claim(state):
        return (f"{info.queue_name}'s newest log entry is an interactive claim",
                "the claiming session owns it")
    return None


def _why(info, state, band: tuple[str, str]) -> str:
    deps = list(getattr(state, "depends_on", ()) or ())
    parts = [f"{state.status}, every dispatch gate open"]
    parts.append(f"Depends on met ({', '.join(deps)})" if deps else "no Depends on")
    parts.append("no live claim")
    parts.append(f"band {band[0]} ({band[1]})")
    return "; ".join(parts)


def view(repo: str, *, now: datetime | None = None) -> View:
    """The whole read for one repo: ready rows in dispatch order, held rows
    with their first hold."""
    if _off_limits(repo):
        return View(repo, [], [], {}, off_limits=True)
    scanned = list(scan_memo.scan_workspace(config.WORKSPACE_ROOT))
    rows = [i for i in scanned if i.repo.lower() == repo.lower()
            and i.status in CLAIMABLE]
    if not rows:
        return View(repo, [], [], {})
    leases = _leases()
    views = _peer_views()
    now = now or datetime.now()
    ready: list[tuple[tuple, ReadyRow]] = []
    held: list[HeldRow] = []
    infos = {}
    for info in rows:
        try:
            state = store.read_state(info.path)
        except Exception as exc:                                     # noqa: BLE001
            held.append(HeldRow(info.queue_name, info.status or "?", info.assigned_to,
                                "unreadable", str(exc), "fix the queue block"))
            continue
        claimed = _claim_hold(info, state, leases, views)
        if claimed is not None:
            held.append(HeldRow(info.queue_name, state.status, state.assigned_to,
                                "claimed", claimed[0], claimed[1]))
            continue
        try:
            holds = dispatch_gates.explain(info, state, quiet=True).holds
        except Exception as exc:                                     # noqa: BLE001
            # An explain that cannot answer must not read as "ready".
            held.append(HeldRow(info.queue_name, state.status, state.assigned_to,
                                "unexplained", str(exc), "run `agentflow queue-pickup`"))
            continue
        if holds:
            first = holds[0]
            held.append(HeldRow(info.queue_name, state.status, state.assigned_to,
                                first.gate, first.reason, first.fix_hint))
            continue
        band = priority.band(info)
        key = priority.dispatch_key(info, scanned, now)
        infos[info.queue_name] = info
        ready.append((key, ReadyRow(info.queue_name, state.status, state.assigned_to,
                                    info.title, band[0], _why(info, state, band))))
    ready.sort(key=lambda pair: (pair[0], pair[1].file))
    held.sort(key=lambda h: h.file)
    return View(repo, [r for _, r in ready], held, infos)


def ready_rows(repo: str, *, now: datetime | None = None) -> list[ReadyRow]:
    """The claimable rows of `repo`, first to pick up first."""
    return view(repo, now=now).ready


def report_lines(v: View) -> list[str]:
    """The human-readable view: one numbered line per ready row with its why,
    then one line counting the held rows (`--json` lists them)."""
    if v.off_limits:
        return []
    lines = []
    for i, row in enumerate(v.ready, 1):
        who = f", {row.assigned_to}" if row.assigned_to else ""
        lines.append(f"{i}. {row.file} [{row.status}{who}]")
        lines.append(f"   {row.why}")
    if v.held:
        lines.append(f"{len(v.held)} held (--json lists each with its first hold)")
    if not v.ready and not v.held:
        lines.append(f"{v.repo}: no Queued or Approved rows")
    return lines
