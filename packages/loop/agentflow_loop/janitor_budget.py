"""The janitor pass's time-budget machinery (Janitor_Pass_Time_Budget_Directive).

Measured 2026-11-12: a full pass ran ~21-30 minutes inside the tick with no
deadline, starving dispatch and the verify lane (the same starvation class as
docs/notes/2026-11-10-verify-lane-timeout-and-starvation.md). This module is
the scheduling half - costs only, never a change to what any kind decides:

WP1/WP4 budgets: `Gate` is one kind's deadline (`gate_for` folds the per-kind
share into the whole-pass cap janitor_pass computes); a kind polls `alive()`
between rows through `budgeted_rows`, and the gate also reaches *inside* a
row: the tree walks a row pays for (`_dir_bytes`, `_unlink_links`) take the
gate's poll through `alive_of`, so a single row cannot outlive the pass
budget (Janitor_Pass_Budget_Inner_Directive item 3). [janitor] kind_budget_s
is a scalar (every kind) or a {kind: seconds} table over KIND_BUDGET_DEFAULTS
- done_worktrees carries the largest share, its ~230-row scan being the
dominant cost. [janitor] pass_budget_s is the whole-pass wall-clock cap
(default 90 s - comfortably under the flow level's ~420 s hard stop, which a
pass must never trip); janitor_pass checks it between kinds, names every kind
it could not reach in out["deferred"], and folds it into the trash purge's
own budget. A spent budget is a yield, never an abort: the kind stops
mid-list, the pass moves on, and starvation is reported, never silent.

WP2 resume cursors: `CursorStore` persists {kind: next-row-index} to
<state_dir>/janitor/cursors.json (atomic tmp + os.replace, the purge_attempts
pattern). The cursor is an index into the kind's deterministic row ordering;
`budgeted_rows` walks the list as a ring from the cursor - wrapping back to
row 0 after the last row - so a reaped row only shifts the ordering, never
hides a row. A kind that finishes its list clears its cursor. Re-doing a row
is always safe: every kind's per-row proof is idempotent. A --dry-run preview
keeps the old contract: no budgets, no cursor writes.

WP3 size cache: `SizeCache` memoises _dir_bytes under
<state_dir>/janitor/dir_sizes.json keyed by (path, fingerprint) where the
fingerprint is (dir mtime, top-level entry count) - cheap to take, catches
direct-child changes; [janitor] size_cache_ttl_s (default 6 h) bounds the
staleness a nested write can hide. Saved once at pass end, never on a preview.

Janitor_Pass_Progress_And_Row_Hardstop adds: `Gate.remaining()` and the
`GatedSeam` wrapper so a seam call inside a row's work (every `seams.git`
subprocess included) short-circuits on a spent gate and cannot outlive the
budget's remaining seconds, and a `ctx["progress"]` hook `budgeted_rows`
reports (kind, rows_done, rows_total) through so a hard-stopped pass still
leaves its last position in janitor.jsonl.

Janitor_Pass_Respects_Budget widens `gate_seams` past git: every seam a row
can block on - `gh`, `list_processes`, `run`, `stop_tree`, `prs`,
`disk_free_gb`, `send_mail` - gets the same short-circuit-plus-timeout-cap
treatment, each with its own "unreadable" dead answer, so the one in-flight
row a dead gate must finish costs milliseconds, not the seam's own timeout.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

#: Per-kind wall-clock share when [janitor] kind_budget_s says nothing; a kind
#: that needs longer gets a named entry in KIND_BUDGET_DEFAULTS.
DEFAULT_KIND_BUDGET_S = 60.0
KIND_BUDGET_DEFAULTS = {"done_worktrees": 240.0}
#: The whole pass's wall-clock cap (WP4) - a pass must fit inside the tick.
#: 90 s leaves the flow level's ~420 s hard stop ample headroom even when a
#: single row's subprocesses run long (Janitor_Pass_Budget_Inner_Directive).
DEFAULT_PASS_BUDGET_S = 90
#: The worktree-size cache's re-walk interval (WP3): a dir whose fingerprint is
#: unchanged is re-measured at most this often. 0 disables the cache.
DEFAULT_SIZE_CACHE_TTL_S = 6 * 3600


def kind_budgets(raw, kind_names) -> dict:
    """[janitor] kind_budget_s -> {kind: seconds}: a scalar applies to every
    kind, a table overrides the per-kind defaults; absent keeps the defaults.
    0 (or a negative) means no per-kind cap for that kind."""
    base = {name: KIND_BUDGET_DEFAULTS.get(name, DEFAULT_KIND_BUDGET_S)
            for name in kind_names}
    if isinstance(raw, dict):
        for name, val in raw.items():
            if name not in base:
                continue
            try:
                base[name] = max(0.0, float(val))
            except (TypeError, ValueError):
                continue
    elif isinstance(raw, (int, float)) and not isinstance(raw, bool):
        base = {name: max(0.0, float(raw)) for name in base}
    return base


class Gate:
    """One kind's share of the pass clock: alive() is False once its deadline
    has passed. gate_for folds the per-kind share into the whole-pass cap, so a
    kind can never notice one without the other; a None deadline never dies."""
    __slots__ = ("_clock", "_deadline")

    def __init__(self, clock, deadline):
        self._clock, self._deadline = clock, deadline

    def alive(self) -> bool:
        return self._deadline is None or self._clock() < self._deadline

    def remaining(self) -> float | None:
        """Seconds left on the deadline (<= 0 when spent), None when the
        gate is unbounded. The GatedSeam timeout cap reads it."""
        if self._deadline is None:
            return None
        return self._deadline - self._clock()


def gate_for(clock, kind_budget_s, pass_deadline) -> Gate:
    """The kind's Gate: deadline = min(now + kind_budget_s, pass_deadline).
    A 0/absent kind budget means no per-kind cap; a None pass_deadline no cap."""
    deadline = clock() + float(kind_budget_s) if kind_budget_s else None
    if pass_deadline is not None:
        deadline = pass_deadline if deadline is None else min(deadline, pass_deadline)
    return Gate(clock, deadline)


def alive_of(ctx):
    """The ctx gate's alive() poll, or None - 'no gate, never dies' - when
    ctx is not a dict or carries none (a --dry-run preview, a hand-built ctx).
    The gate-aware walks (_dir_bytes, _unlink_links, the ctx-scoped dir_bytes)
    take it as their `alive` argument."""
    gate = ctx.get("gate") if isinstance(ctx, dict) else None
    return gate.alive if gate is not None else None


class GatedSeam:
    """A ctx-gate wrapper for a seam callable - the pass's hard stop inside a
    row's own work (Janitor_Pass_Progress_And_Row_Hardstop item 2). A spent
    gate returns `dead` without calling fn at all: a `git status` the budget
    can no longer afford is never spawned. A live gate forwards; with
    `cap_timeout` it first tries `timeout=<seconds left>` so the one
    subprocess a row is stuck inside cannot outlive the pass either - a seam
    that does not take the kwarg (every test's fake) gets the plain call. No
    gate on ctx (a preview, a hand-built ctx) is the old contract: fn,
    untouched. Unknown attributes delegate to fn so a test's call-recording
    spy survives the wrap (sm.git.calls keeps working after the wrap)."""
    def __init__(self, fn, ctx, dead=None, cap_timeout: bool = False):
        self._fn, self._ctx = fn, ctx
        self._dead, self._cap = dead, cap_timeout

    def rebind(self, ctx) -> None:
        """Point the wrapper at a new pass's ctx - a seams namespace reused
        across passes keeps one wrapper whose gate is always the live one
        instead of stacking wrappers that read a dead pass's ctx."""
        self._ctx = ctx

    def __call__(self, *args, **kwargs):
        gate = self._ctx.get("gate") if isinstance(self._ctx, dict) else None
        if gate is None:
            return self._fn(*args, **kwargs)
        remaining = gate.remaining()
        if remaining is not None and remaining <= 0:
            return self._dead
        if self._cap and remaining is not None:
            cap_s = max(0.25, remaining)
            if "timeout" in kwargs:
                # The caller passed its own timeout - clamp it to the
                # seconds left, never widen it; timeout=None is 'uncapped',
                # which the cap becomes.
                given = kwargs["timeout"]
                kwargs = {**kwargs,
                          "timeout": min(float(given), cap_s)
                          if isinstance(given, (int, float)) else cap_s}
                return self._fn(*args, **kwargs)
            try:
                return self._fn(*args, timeout=cap_s, **kwargs)
            except TypeError:
                pass                    # the seam takes no timeout kwarg
        return self._fn(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._fn, name)


#: Seams the pass gate wraps beside git (Janitor_Pass_Respects_Budget: the
#: git-only wrap left every other subprocess a row can spawn uncapped - a
#: 120 s `gh`, a 60 s process-table read, a 600 s `uv cache prune`, a taskkill,
#: a mailbox send, a volume read can each outlive the whole pass cap). Each
#: name maps to (dead value on a spent gate, cap the call's timeout at the
#: seconds left): the dead value is always that seam's own "unreadable /
#: failed" answer, so a spent budget fails the row's proof closed - a keep,
#: never a reap on a truncated read.
_PASS_SEAM_DEAD = {
    "gh": ((-1, ""), True),          # pr_state/_branch_pr_record: unreadable = keep
    "list_processes": ([], True),    # empty table: every in-use check fails closed
    "run": (None, True),             # uv cache prune: no run seam, nothing freed
    "stop_tree": (None, False),      # holders stay: the tree is still busy, kept
    "prs": (None, False),            # None = 'cannot answer': the class is skipped
    "disk_free_gb": (None, False),   # None = unreadable: tier ok, kind reports so
    "send_mail": (False, False),     # not sent: no cooldown stamp, retries next pass
}


def _wrap_seam(seams, name, ctx, dead, cap_timeout) -> None:
    """Wrap seams.<name> in a ctx-gated call, rebinding a previous pass's
    wrapper instead of stacking a second one over it."""
    fn = getattr(seams, name, None)
    if isinstance(fn, GatedSeam):
        fn.rebind(ctx)
    elif callable(fn):
        try:
            setattr(seams, name,
                    GatedSeam(fn, ctx, dead=dead, cap_timeout=cap_timeout))
        except (AttributeError, TypeError):
            pass


def gate_seams(seams, ctx) -> None:
    """Put the pass's Gate on every seam a row can block on (the hard stop
    inside a row - Janitor_Pass_Progress_And_Row_Hardstop item 2, widened
    past git-only by Janitor_Pass_Respects_Budget). default_seams routes
    every git caller through the `_git_box` indirection so kinds can capture
    `seams.git`/`seams.branches` early and still see the live gate; a test
    seams that sets `.git` directly is wrapped in place, like every other
    named seam. Rebinding a previous pass's wrapper keeps one namespace
    reusable across passes instead of stacking wrappers over a dead pass's
    ctx."""
    box = getattr(seams, "_git_box", None)
    if isinstance(box, dict) and callable(box.get("fn")):
        if isinstance(box["fn"], GatedSeam):
            box["fn"].rebind(ctx)
        else:
            box["fn"] = GatedSeam(box["fn"], ctx, dead=(-1, ""),
                                cap_timeout=True)
    else:
        _wrap_seam(seams, "git", ctx, dead=(-1, ""), cap_timeout=True)
    for name, (dead, cap) in _PASS_SEAM_DEAD.items():
        _wrap_seam(seams, name, ctx, dead, cap)


#: Back-compat name for callers predating the widened wrap.
gate_git_seam = gate_seams


#: A kind's in-flight progress record is rewritten at most this often -
#: frequent enough that a hard-stopped pass still shows roughly where it
#: died, sparse enough that a 300-row kind adds ~a line per interval, not
#: per row.
PROGRESS_INTERVAL_S = 10.0


class ProgressLog:
    """The per-kind incremental record budgeted_rows feeds through
    ctx["progress"]: {kind, started, elapsed_s, rows_done, rows_total,
    deferred, complete} lines in janitor.jsonl. Before this the only pass
    record landed at pass END, so every hard-stopped pass - the worst
    overruns - wrote nothing at all. note() is the per-row hook (throttled
    on the pass clock); finish() writes the kind's final record whether it
    completed, deferred or crashed. `counts` keeps the last (done, total)
    per (sub-)kind so finish() can aggregate a kind's phase rings."""
    def __init__(self, settings, clock, dry_run: bool):
        self._settings, self._clock, self._dry = settings, clock, dry_run
        self._started: dict = {}      # kind -> (monotonic t0, iso t0)
        self._written: dict = {}      # kind -> last monotonic write
        self.counts: dict = {}        # kind -> (rows_done, rows_total)

    def begin(self, kind: str) -> None:
        if kind not in self._started:
            self._started[kind] = (
                self._clock(),
                datetime.now(timezone.utc).isoformat(timespec="seconds"))

    def note(self, kind: str, done: int, total: int) -> None:
        self.counts[kind] = (done, total)
        self.begin(kind)
        t = self._clock()
        if t - self._written.get(kind, -1e18) < PROGRESS_INTERVAL_S:
            return
        self._written[kind] = t
        self._emit(kind, done, total, False, t, ())

    def finish(self, kind: str, deferred=()) -> None:
        done, total, seen = 0, 0, False
        for key, (d, n) in self.counts.items():
            if key == kind or key.startswith(f"{kind}:"):
                done, total, seen = done + d, total + n, True
        self._emit(kind, done if seen else None, total if seen else None,
                   True, self._clock(), deferred)

    def _emit(self, kind, done, total, complete: bool, t, deferred) -> None:
        from agentflow_loop.janitor_quarantine import _log      # lazy: cycle
        started = self._started.get(kind)
        _log(self._settings,
             {"kind": kind, "complete": complete,
                  "started": started[1] if started else None,
                  "elapsed_s": round(t - started[0], 1) if started else None,
                  "rows_done": done, "rows_total": total,
                  "deferred": list(deferred), "dry_run": self._dry})


def _cursors_path(settings) -> Path:
    return Path(settings.state_dir) / "janitor" / "cursors.json"


class CursorStore:
    """Per-kind resume cursors persisted to <state_dir>/janitor/cursors.json.
    position() reads the next unprocessed row index in the kind's deterministic
    ordering; save()/clear() rewrite the file atomically (tmp + os.replace, the
    janitor_trash._save_purge_attempts pattern - durable mid-pass, never raises
    on a write failure: bookkeeping must not break a pass)."""
    def __init__(self, settings):
        self._path = _cursors_path(settings)
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        self._data = data if isinstance(data, dict) else {}

    def position(self, kind: str) -> int:
        try:
            return max(0, int(self._data.get(kind) or 0))
        except (TypeError, ValueError):
            return 0

    def save(self, kind: str, index: int) -> None:
        index = max(0, int(index))
        if self._data.get(kind) == index:
            return
        self._data[kind] = index
        self._flush()

    def clear(self, kind: str) -> None:
        if kind not in self._data:
            return
        self._data.pop(kind, None)
        self._flush()

    def _flush(self) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_name(self._path.name + ".tmp")
            tmp.write_text(json.dumps(self._data, indent=1, sort_keys=True),
                           encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError:
            pass


def budgeted_rows(ctx, kind: str, entries, out=None):
    """Yield `entries` from the kind's saved cursor, in its deterministic
    order, while the kind's Gate stays alive - then record the resume cursor
    and name the deferral in out["deferred"].

    The list is walked as a ring: the pass starts at the cursor, wraps to row
    0 after the last row, and stops where the clock ran out, so every row is
    visited over successive passes regardless of where the list shrank or grew
    (a reaped row shifts indexes; the ring still reaches each survivor). A kind
    that finishes its list clears its cursor. One row always processes even on
    a dead gate - the queue ring's own rule (a chronically spent share still
    completes one unit per pass, so the ring keeps advancing).

    ctx["gate"] absent/deadline-None and ctx["cursors"] absent mean the old
    contract: iterate the whole list from row 0, write nothing - the --dry-run
    preview and any hand-built ctx behave exactly as before this machinery.

    ctx["progress"], when present, is called as (kind, rows_done, rows_total)
    after each yielded row - the janitor pass's throttled progress recorder
    hangs off it so a hard-stopped kind still leaves its position in
    janitor.jsonl (Janitor_Pass_Progress_And_Row_Hardstop item 1).
    """
    store, gate = ctx.get("cursors"), ctx.get("gate")
    prog = ctx.get("progress")
    entries = list(entries)
    n = len(entries)
    if not n:
        return
    start = (store.position(kind) if store is not None else 0) % n
    processed = 0
    try:
        while processed < n:
            if processed and gate is not None and not gate.alive():
                break
            yield entries[(start + processed) % n]
            processed += 1
            if prog is not None:
                prog(kind, processed, n)
    finally:
        if store is not None:
            if processed >= n:
                store.clear(kind)
            else:
                idx = (start + processed) % n
                store.save(kind, idx)
                if out is not None:
                    out.setdefault("deferred", []).append(
                        f"{kind}: at row {idx}/{n}")


def _fingerprint(path: Path):
    """The cheap change signal for a dir's byte size: its own mtime plus the
    top-level entry count (one scandir). Direct-child creates/removes bump it;
    a nested write does not - the TTL bounds that staleness. None when the dir
    cannot be stat'd (the caller then pays nothing and caches nothing)."""
    try:
        st = path.stat()
        with os.scandir(path) as it:
            count = sum(1 for _ in it)
        return (st.st_mtime, count)
    except OSError:
        return None


def _sizes_path(settings) -> Path:
    return Path(settings.state_dir) / "janitor" / "dir_sizes.json"


class SizeCache:
    """_dir_bytes memoised under <state_dir>/janitor/dir_sizes.json so a pass
    re-walks a worktree at most every ttl_s seconds or when its fingerprint
    changed - the os.walk per reported/reapable row was the done_worktrees
    kind's dominant cost (WP3). Bytes are informational there (candidate table,
    freed-bytes log, the doctor's reapable total), never a keep/reap input, so
    a within-TTL estimate is honest. flush() writes once at pass end and drops
    entries whose dirs are gone."""
    def __init__(self, settings, ttl_s: float = DEFAULT_SIZE_CACHE_TTL_S):
        self._path = _sizes_path(settings)
        self._ttl = float(ttl_s or 0)
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        self._data = data if isinstance(data, dict) else {}
        self._dirty = False

    def dir_bytes(self, path: Path, now_ts: float | None = None,
                  alive=None) -> int:
        """The dir's byte size from the cache while fingerprint and TTL hold;
        a miss re-walks and records it. An unstat-able dir is 0, uncached -
        _dir_bytes' own fail-open. `alive` is the pass gate's poll: a spent
        gate skips the walk outright (0, uncached), and a walk the gate kills
        mid-way returns its partial total uncached - a truncated measurement
        must never be remembered as truth."""
        fp = _fingerprint(path)
        if fp is None:
            return 0
        ts = now_ts if now_ts is not None else time.time()
        rec = self._data.get(str(path))
        if isinstance(rec, dict) and rec.get("fp") == list(fp) \
                and ts - float(rec.get("ts") or 0) < self._ttl:
            return int(rec.get("bytes") or 0)
        if alive is not None and not alive():
            return 0                            # gate spent: skip the walk
        from agentflow_loop.janitor_quarantine import _dir_bytes
        size = _dir_bytes(path, alive=alive)
        if alive is not None and not alive():
            return int(size)                    # partial: honest, never cached
        self._data[str(path)] = {"bytes": int(size), "fp": list(fp), "ts": ts}
        self._dirty = True
        return int(size)

    def forget(self, path: Path) -> None:
        """Drop a reaped dir's entry so a same-named successor can never read
        its stale size."""
        if self._data.pop(str(path), None) is not None:
            self._dirty = True

    def flush(self) -> None:
        """Write the cache once per pass, pruning entries for dirs no longer
        on disk (reaped or removed by hand). Never raises."""
        if not self._dirty:
            return
        self._data = {k: v for k, v in self._data.items() if Path(k).exists()}
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_name(self._path.name + ".tmp")
            tmp.write_text(json.dumps(self._data, sort_keys=True),
                           encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError:
            pass
        self._dirty = False


def dir_bytes(ctx, path: Path, now=None) -> int:
    """ctx-scoped _dir_bytes: the pass's SizeCache when ctx carries one, the
    plain walk otherwise (a hand-built ctx pays the old cost). Either way the
    walk runs under the ctx gate's poll: a spent gate costs 0 without walking,
    a gate dying mid-walk returns the partial total."""
    cache = ctx.get("sizes") if isinstance(ctx, dict) else None
    alive = alive_of(ctx)
    if cache is None:
        from agentflow_loop.janitor_quarantine import _dir_bytes
        return _dir_bytes(path, alive=alive)
    ts = None
    if now is not None:
        try:
            ts = now.timestamp()
        except (AttributeError, TypeError):
            ts = None
    return cache.dir_bytes(path, now_ts=ts, alive=alive)
