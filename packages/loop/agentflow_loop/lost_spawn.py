"""The lost-spawn class and its recovery (Lost_Spawn_Sweep_Directive, plan G6).

A dispatch can write `In progress` and then die before the agent ever ran:
the tick fell over between claim and launch, or the launch itself died
leaving nothing. What remains is the claim, and at most a run record whose
recorded process is already gone and whose dispatch log never grew - the
shape the #1111 rework row sat in for ~2 beats before a hand cycled it.

That shape is `lost-spawn`, a class of its own beside - never inside - the
dead-run classes diagnose_run produces:

- a dead run left output in its log; the classifier reads that tail and the
  cause lands the row in Blocked;
- a lost spawn left nothing; there is no tail to diagnose, and the right
  move is the requeue the dead dispatch would have made itself.

Detection stays record+log based and fails closed: a live recorded pid, a
log written inside LOST_SPAWN_MIN, any byte of child output, a pending
dispatch marker, a supervisor-owned devin record or a claim not provably
this install's all read as "leave it alone" - no live child is ever
touched.

Recovery is the existing guard path, not the death classifier's: the row
moves In progress -> Blocked with the cause on the note, then
Blocked -> Queued -> Approved through the queue's own set_status verbs,
where _delegate_requeue_check's bounds (cause in the note, once per
directive per hour, no reassignment) apply exactly as they do to a
delegate's requeue. A refusal stops the chain at whatever state the guard
left - on an install that does not delegate the tick the Queued write
refuses like every other tick requeue and the row sits Blocked with
cause=lost-spawn on it, the same fail-closed posture queue_bookkeeping
documents for its own writes.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

#: The directive's bound: an `In progress` row with no live child and no log
#: growth past this window is a lost spawn. Deliberately shorter than the
#: dead-run sweep's RUN_SILENT_MIN (20) - a run that never produced output
#: has nothing to be "quiet" about; the wait is only the child's own time
#: to produce its first byte.
LOST_SPAWN_MIN = 10

#: How old this install's own `-> In progress` claim must be before a row
#: with no run record can be called lost - the same bound
#: dispatch_txn.PHANTOM_GRACE_S uses for its marker-less reap. Inside it a
#: dispatch may legitimately still be mid-setup (claim, worktree,
#: provision, launch); the pending-marker check is the other half of the
#: guard.
STALE_CLAIM_S = 900

#: The death class recorded on the row's Blocked and requeue notes -
#: `cause=lost-spawn`, distinct from every diagnose_run cause and from the
#: tick's once-ever auto-retry marker.
CAUSE = "lost-spawn"


def _log_state(log) -> str:
    """'content' when the run's dispatch log exists and holds output,
    'empty' when it exists and never grew a byte, 'missing' when there is
    no path recorded or no file at it."""
    if not log:
        return "missing"
    try:
        return "empty" if Path(log).stat().st_size == 0 else "content"
    except OSError:
        return "missing"


def _started_old_enough(run: dict, now: datetime, minutes: int) -> bool:
    """The record's `started` stamp is at least `minutes` behind `now`.
    An absent or unparseable stamp reads False - the missing-log case has
    no other clock, and guessing is how a fresh spawn gets reaped early."""
    try:
        started = datetime.fromisoformat(str(run.get("started"))).replace(tzinfo=None)
        return (now.replace(tzinfo=None) - started).total_seconds() >= minutes * 60
    except (TypeError, ValueError):
        return False


def is_lost(run: dict, now: datetime) -> bool:
    """The record half of the verdict, after the caller proved silence.

    The caller already checked the recorded pid is dead and every log quiet
    past LOST_SPAWN_MIN; this asks the one question that splits a lost
    spawn from an ordinary dead run - did the child ever produce output?
    An existing log's own mtime already proved the quiet window; a missing
    log falls back on the record's `started` stamp for the same bound."""
    state = _log_state(run.get("log"))
    if state == "content":
        return False
    if state == "missing":
        return _started_old_enough(run, now, LOST_SPAWN_MIN)
    return True


def marker_pending(state_dir, repo: str, file: str) -> bool:
    """True while a dispatch_pending marker names this row - in flight or
    stale and waiting on the transaction sweep, either way not this
    sweep's to judge. An unreadable marker dir reads 'pending': we cannot
    prove there is no dispatch in flight."""
    try:
        from directive_queue_mcp import dispatch_txn
        want = (str(repo).lower(), str(file).lower())
        return any(dispatch_txn._key(m) == want
                   for m in dispatch_txn._markers(state_dir))
    except Exception:                                        # noqa: BLE001
        return True


def note_for(run: dict) -> str:
    """The Blocked/requeue note for a record-backed lost spawn - the cause
    first so the queue log's classifiers and its human readers both find
    it; the '; started' tail matches the dead-run notes' own shape."""
    return (f"{CAUSE}: run pid {run.get('pid')} is gone and its log never "
            f"grew; started {run.get('started')}")


def requeue(deps, repo: str, file: str, note: str, out: dict) -> bool:
    """Move the row In progress -> Blocked -> Queued -> Approved, each write
    through the queue's own set_status so every guard an edge already
    carries applies unchanged: the Blocked write records cause=lost-spawn,
    the requeue pair rides _delegate_requeue_check's bounds (cause in the
    note, once per directive per hour, no reassignment). A refusal stops
    the chain at whatever state the guard left: the Blocked classification
    stands, the refusal is reported, and nothing is worked around - the
    same discipline queue_bookkeeping's own writes keep."""
    result = deps.set_status(repo, file, "Blocked", "In progress",
                             note=note[:300])
    if "error" in result:
        out["errors"].append(
            f"{repo}/{file}: lost-spawn block refused: {result['error']}")
        return False
    result = deps.set_status(repo, file, "Queued", "Blocked",
                             note=note[:300])
    if "error" in result:
        out["errors"].append(
            f"{repo}/{file}: lost-spawn requeue refused: {result['error']}")
        out["blocked"].append(f"{repo}/{file}")
        return False
    result = deps.set_status(repo, file, "Approved", "Queued",
                             note=note[:300])
    if "error" in result:
        out["errors"].append(
            f"{repo}/{file}: lost-spawn approve refused: {result['error']}")
        out["blocked"].append(f"{repo}/{file}")
        return False
    out["requeued"].append(f"{repo}/{file}")
    return True
