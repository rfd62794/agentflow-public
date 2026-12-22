"""The ownership sweep (Ownership_Lease_Expiry_Directive): no queue row sits
owned by an actor for an extended period without proof of life.

Shaped like queue_bookkeeping.py: the judgment is pure (ownership_lease.judge,
fed a plain dict of facts), the effects ride one fakeable `seams` namespace
built by default_seams, and the whole pass is flag-gated and dry-run-defaulted
under [queue]:

  ownership_sweep = true           # opt-in, default off
  ownership_sweep_dry_run = true   # default true: plans and logs, writes nothing

Two verdicts, two bounded actions:

- stale-in-progress: the row's run is dead and neither its run record nor its
  status log has shown life inside `ownership_stale_in_progress_hours`
  (default 6). Released ONLY when the branch holds zero commits beyond main
  and the worktree is clean and pushed: In progress -> Blocked with the cause,
  then Blocked -> Queued -> Approved under the tick's auto-retry marker -
  headless_death._requeue's exact three writes through the seams verb (the
  same AUTO_RETRY_ACTOR stamps them, so _auto_retry's once-ever bound and a
  delegate install's _delegate_requeue_check apply unchanged; the marker
  makes them impossible to borrow). Anything with work - commits ahead,
  unpushed or a dirty tree - is reported under `unsafe` and moved never:
  salvage stays the dead-run path's business.
- owner-offline: a Queued/Approved/In progress/Blocked row whose assignee is
  gone for good (`ownership_offline_actors`, default claude-cloud) or whose
  presence hello is older than `ownership_owner_offline_days` (default 3) is
  reassigned through the queue's own same-status write with the reason in
  the note - unless its branch carries unpushed or uncommitted work (the
  same `unsafe` report). An interactive claim is skipped like
  queue_maintenance skips it: a marked claim is a live session, not a
  dispatch record this sweep can judge.

Every write goes through deps.set_status - the tick actor
(queue_block.AUTO_RETRY_ACTOR) - so the queue's own refusal rules and the
delegate envelope bound them exactly as they bound the bookkeeping steps;
on installs that do not name it, writes are refused and counted in
`refused` (fail closed). A refusal is logged and never retried in the same
tick. Protected repos (the bookkeeping _protected union) are skipped before
any read: never written, never inspected beyond the name.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from directive_queue_mcp import config as queue_config
from directive_queue_mcp import queue_block, store

from agentflow_loop import ownership_lease

FLAG = "ownership_sweep"
DRY_FLAG = f"{FLAG}_dry_run"

OWNED = ownership_lease.OWNED_STATUSES


def _label(d) -> str:
    return (getattr(d, "queue_label", "") or "").strip()


def _file(d) -> str | None:
    """The directive's queue name - 'rebuild/Foo.md' for a subdirectory row."""
    path = getattr(d, "path", None)
    if path is None:
        return None
    from directive_queue_mcp import scanner
    return scanner.queue_name(path)


def _branch(d) -> str | None:
    return getattr(d, "queue_branch", None) or getattr(d, "branch", None)


def _protected(settings) -> frozenset[str]:
    """queue_bookkeeping._protected's union, copied: the queue's own
    PROTECTED_REPOS floor plus the install's protected list."""
    return frozenset(getattr(settings, "protected", ()) or ()) | set(
        queue_config.PROTECTED_REPOS)


def _parse_dt(value) -> datetime | None:
    """An ISO timestamp -> naive local datetime; None when unreadable."""
    try:
        dt = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt


def _last_log_at(queue_log) -> datetime | None:
    """The newest parseable status-log timestamp (entries are chronological,
    so the last entry's stamp); None when none parses."""
    for entry in reversed(tuple(queue_log or ())):
        match = queue_block._LOG_TS_RE.match(str(entry).lstrip("- "))
        if match:
            try:
                return datetime.strptime(match.group(1), "%Y-%m-%d %H:%M")
            except ValueError:
                continue
    return None


# --- the real seams ---------------------------------------------------------


def _worktree_dir(repo: str, branch: str | None) -> Path | None:
    """The run's worktree dir (headless_death._worktree_dir's naming), or
    None when the row has no branch or the worktree is gone - both read as
    "no work anywhere" to the unsafe checks below."""
    if not repo or not branch:
        return None
    path = queue_config.WORKTREES_ROOT / f"{repo}--{branch.split('/', 1)[-1]}"
    return path if path.is_dir() else None


def _ahead(worktree: Path, base: str) -> int | None:
    """Commits on the worktree HEAD beyond `base` (its remote-tracking ref
    when one exists, the bare name else). None when unmeasurable - a guess
    here is how finished work gets re-run."""
    refs = store.remote_tracking_refs(worktree, base)
    got = store.git(worktree, "rev-list", "--count", f"{refs[0] if refs else base}..HEAD")
    if got.returncode != 0:
        return None
    try:
        return int(got.stdout.strip() or 0)
    except ValueError:
        return None


def _unpushed(worktree: Path) -> int | None:
    """Commits on the worktree HEAD that no remote-tracking ref reaches -
    the pushed-or-not measure that needs no configured upstream. None when
    unmeasurable."""
    got = store.git(worktree, "rev-list", "--count", "HEAD", "--not", "--remotes")
    if got.returncode != 0:
        return None
    try:
        return int(got.stdout.strip() or 0)
    except ValueError:
        return None


def _dirty(worktree: Path) -> bool | None:
    """Uncommitted work in the worktree (porcelain non-empty); None when
    unmeasurable."""
    got = store.git(worktree, "status", "--porcelain")
    return bool(got.stdout.strip()) if got.returncode == 0 else None


def _presence_actors() -> dict:
    """actor -> its newest presence hello (naive local), from the same hub
    read oversight._connected_entities makes. A failed or unconfigured read
    is {} - fail safe: no presence data can never make a tracked-by-presence
    actor offline (a declared offline_actors member needs none)."""
    try:
        from agentflow_loop import oversight
        rows = (oversight._connected_entities() or {}).get("items") or []
    except Exception:                                                    # noqa: BLE001
        return {}
    out: dict = {}
    for row in rows:
        actor = str(row.get("actor") or "")
        seen = _parse_dt(row.get("hello_at"))
        if actor and seen is not None and seen > (out.get(actor) or datetime.min):
            out[actor] = seen
    return out


def default_seams(settings, deps, now: datetime | None = None) -> SimpleNamespace:
    """Every effect and read the sweep makes, behind one fakeable
    namespace - queue_bookkeeping.default_seams' shape. The verbs are the
    deps seam's own (deps.set_status stamps AUTO_RETRY_ACTOR); the run's
    liveness is runner.record_alive, the same read dead_agents makes."""
    from directive_queue_mcp import runner
    now = now or datetime.now()
    return SimpleNamespace(
        worktree_dir=_worktree_dir,
        ahead=_ahead,
        unpushed=_unpushed,
        dirty=_dirty,
        presence=_presence_actors,
        last_log_at=_last_log_at,
        run_alive=lambda run: bool(run) and runner.record_alive(run, deps.pid_alive, now),
        set_status=lambda repo, file, status, expected, **kw:
            deps.set_status(repo, file, status, expected, **kw),
    )


# --- the pass over the rows ---------------------------------------------------


def _work_facts(seams, worktree, base: str) -> tuple:
    """(ahead, unpushed, dirty) for the row's worktree; all-zero when there
    is no worktree to hold work, all-None when a git read fails - an
    unmeasurable tree is unsafe by construction, never releasable."""
    if worktree is None:
        return (0, 0, False)
    try:
        return (seams.ahead(worktree, base), seams.unpushed(worktree),
                seams.dirty(worktree))
    except Exception:                                                    # noqa: BLE001
        return (None, None, None)


def _unsafe_evidence(ahead, unpushed, dirty, *, check_ahead: bool) -> str | None:
    """The held-work evidence string, or None when the branch/worktree is
    clean enough to act on. An unmeasurable read is itself evidence - but
    `ahead` only gates the release path (check_ahead); a reassign holds only
    on unpushed or uncommitted work."""
    if unpushed is None or dirty is None or (check_ahead and ahead is None):
        return "worktree state unmeasurable"
    parts = []
    if check_ahead and ahead:
        parts.append(f"{ahead} commit(s) ahead")
    if unpushed:
        parts.append("unpushed")
    if dirty:
        parts.append("dirty worktree")
    return " / ".join(parts) if parts else None


def _call(seams, repo: str, file: str, status: str, expected: str, **kw) -> dict:
    """One queue verb with the sweep's discipline: an exception reads as a
    refusal dict - logged and counted by the caller, never retried."""
    try:
        return seams.set_status(repo, file, status, expected, **kw) or {}
    except Exception as exc:                                             # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}


def _release(seams, repo: str, file: str, note: str, out, log) -> None:
    """headless_death._requeue's exact three writes through the seams verb:
    In progress -> Blocked with the cause, then Blocked -> Queued and
    Queued -> Approved under the tick's auto-retry marker. The first refusal
    stops the chain where the last good write landed - never retried this
    tick, never worked around with another verb."""
    marker = f"{queue_block.AUTO_RETRY_MARKER} {note}"
    for status, expected, write_note in (
            ("Blocked", "In progress", note),
            ("Queued", "Blocked", marker),
            ("Approved", "Queued", marker)):
        result = _call(seams, repo, file, status, expected, note=write_note)
        if "error" in result:
            log(f"ownership (stale-in-progress) release refused: "
                f"{repo}/{file}: {result['error']}")
            out["refused"].append(f"{repo}/{file}: {result['error']}")
            return
    out["released"].append(f"{repo}/{file}")


def _reassign(seams, repo: str, file: str, status: str, old: str, new: str,
              reason: str, out, log) -> None:
    """The queue's own same-status write carrying the new assignee and the
    evidence note - `assignee old -> new` lands in the status log itself."""
    note = f"ownership: {old} offline ({reason}); reassigned to {new}"
    result = _call(seams, repo, file, status, status, assigned_to=new, note=note)
    if "error" in result:
        log(f"ownership (owner-offline) reassign refused: "
            f"{repo}/{file}: {result['error']}")
        out["refused"].append(f"{repo}/{file}: {result['error']}")
    else:
        out["reassigned"].append(f"{repo}/{file}: {old} -> {new}")


def _row(d, last_runs: dict, now, osettings, protected, dry_run,
         log, seams, last_seen_of, out) -> None:
    """Judge one scanned row and act on a non-OK verdict."""
    status = _label(d)
    if status not in OWNED:
        return
    repo, file = getattr(d, "repo", None), _file(d)
    if not repo or not file:
        return
    label = f"{repo}/{file}"
    if repo in protected:
        out["skipped"].append(f"{label}: protected repo")
        return
    queue_log = tuple(getattr(d, "queue_log", ()) or ())
    # queue_maintenance's own line: a marked interactive claim is a live
    # session nobody dispatched, never a dead run record. The next phase may
    # lease-expire it properly; this sweep only judges dispatch records.
    if status == "In progress" and queue_block.interactive_claimed(queue_log):
        return
    run = last_runs.get((str(repo).lower(), file.lower()))
    try:
        run_alive = seams.run_alive(run) if status == "In progress" else True
    except Exception:                                                    # noqa: BLE001
        run_alive = False
    assigned = str(getattr(d, "assigned_to", "") or "")
    verdict = ownership_lease.judge(
        {"status": status, "assigned_to": assigned or None,
         "run_alive": run_alive,
         "last_run_at": _parse_dt((run or {}).get("started")),
         "last_log_at": seams.last_log_at(queue_log),
         "last_seen": last_seen_of(assigned) if assigned else None},
        now, osettings)
    if verdict.kind == ownership_lease.OK:
        return
    log(f"ownership ({verdict.kind}): {label} ({verdict.reason})")

    base = getattr(d, "base_branch", None) or "main"
    ahead, unpushed, dirty = _work_facts(seams, seams.worktree_dir(repo, _branch(d)), base)

    if verdict.kind == ownership_lease.STALE_IN_PROGRESS:
        evidence = _unsafe_evidence(ahead, unpushed, dirty, check_ahead=True)
        if evidence is not None:
            log(f"ownership ({verdict.kind}): {label} unsafe - {evidence}")
            out["unsafe"].append(f"{label}: {evidence}")
            return
        if dry_run:
            line = (f"ownership ({verdict.kind}) would release: {label} "
                    f"({verdict.reason})")
            out["planned"].append(line)
            log(line)
            return
        _release(seams, repo, file, verdict.reason, out, log)
        return

    if verdict.kind == ownership_lease.OWNER_OFFLINE:
        new = ownership_lease.plan_reassign(
            {"assigned_to": assigned}, osettings, default_assignee=None)
        if new is None or new in protected:
            out["skipped"].append(f"{label}: no safe reassign target")
            return
        evidence = _unsafe_evidence(ahead, unpushed, dirty, check_ahead=False)
        if evidence is not None:
            log(f"ownership ({verdict.kind}): {label} unsafe - {evidence}")
            out["unsafe"].append(f"{label}: {evidence}")
            return
        if dry_run:
            line = (f"ownership ({verdict.kind}) would reassign to {new}: "
                    f"{label} ({verdict.reason})")
            out["planned"].append(line)
            log(line)
            return
        _reassign(seams, repo, file, status, assigned, new, verdict.reason,
                  out, log)


def sweep(settings, deps, directives, last_runs, now, *, log=None,
          seams=None) -> dict:
    """One ownership pass over the scanned queue rows; the tick merges the
    result under out["ownership"]. `ownership_sweep` off returns before any
    seam call; the dry-run sibling (default true) plans and writes nothing.
    Never raises - a broken pass is an entry in `errors`, never a lost tick."""
    out = {"planned": [], "released": [], "reassigned": [], "skipped": [],
           "refused": [], "errors": [], "unsafe": []}
    queue = getattr(settings, "queue", None) or {}
    if not queue.get(FLAG):
        return out
    log = log or (lambda line: None)
    try:
        seams = seams or default_seams(settings, deps, now)
        osettings = ownership_lease.from_queue_config(queue)
        dry_run = queue.get(DRY_FLAG, True)
        protected = _protected(settings)
        presence_map: dict | None = None

        def last_seen_of(actor: str):
            # A declared-gone actor needs no presence read - judge's
            # offline_actors rule fires on the name alone, so the hub is
            # only asked when a live-lane assignee is actually on a row.
            if actor in osettings.offline_actors:
                return None
            nonlocal presence_map
            if presence_map is None:
                try:
                    presence_map = seams.presence() or {}
                except Exception as exc:                                 # noqa: BLE001
                    presence_map = {}
                    # One line, then nothing moves: a presence read that
                    # failed means no last_seen exists to judge against.
                    log(f"ownership presence read failed: {exc}")
            return presence_map.get(actor)

        for d in directives or ():
            _row(d, last_runs or {}, now, osettings, protected,
                 dry_run, log, seams, last_seen_of, out)
    except Exception as exc:                                             # noqa: BLE001
        out["errors"].append(f"ownership sweep failed: {exc}")
    return out
