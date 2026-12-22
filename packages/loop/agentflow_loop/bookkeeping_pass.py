"""One queue-bookkeeping pass's budget clock, rotation cursor and row cache.

queue_bookkeeping's steps (a) and (b) pay a network cost per candidate row
(service.merge_verdict refreshes the target ref and fetches the row's branch;
each git call is capped at 60s, but nothing capped how MANY rows a pass
measured). On 2026-11-18 that overran the flow level's 420s hard-stop twice and
hung the tick 2400s once. This module is the bound, kept apart from the
decision code so queue_bookkeeping stays about WHAT is decided:

- a wall-clock budget checked BEFORE each network measurement, never inside
  one (a measurement in flight finishes - its git calls carry their own hard
  timeouts);
- a rotation cursor per step: the first row a spent budget left unchecked is
  where the next pass resumes, so no row starves;
- a row cache keyed on the row's fingerprint: an unchanged, already-measured
  row is replayed at zero cost inside its TTL;
- a fetch-failure backoff, so a dead remote costs one timeout per window.

State is ``<state_dir>/queue-bookkeeping-cache.json`` (never a checkout),
written atomically, with an in-process copy when the write fails; with no
state_dir at all each pass starts fresh (still budgeted). Corrupt or absent state
reads as empty - it costs a re-measure,
never an exception, and never changes a decision.
"""

from __future__ import annotations

import bisect
import contextlib
import json
import math
import os
import subprocess
import tempfile
import time
from pathlib import Path

#: The pass's wall-clock budget in seconds (override: ``[queue]
#: queue_bookkeeping_budget_s``). Small on purpose: the sweep runs inside the
#: flow level's 420s, and a deferred row is only measured a pass later.
DEFAULT_BUDGET_S = 60.0
BUDGET_KEY = "queue_bookkeeping_budget_s"

#: Row-cache lifetimes (seconds). A "not merged" or refused answer can flip when
#: main moves, so it expires fast; a planned Done / never-diverged one is stable.
NEGATIVE_TTL_S = 300.0
POSITIVE_TTL_S = 3600.0
#: A row answer keyed on the repo's ref snapshot (bookkeeping_tips): the key
#: already covers every git fact the verdict reads, so the answer is stable
#: until a tip or the row file moves. This is only the backstop against a
#: fact the key cannot see; it must outlast the gap between passes (30-60
#: minutes on the Tower), which NEGATIVE_TTL_S never did - the reason the
#: cache almost never hit.
KEYED_TTL_S = 6 * 3600.0
#: A repo whose fetch failed (dead remote, auth) is not fetched again this long.
FETCH_FAIL_TTL_S = 600.0
#: One measurement slower than this marks its repo slow for the rest of the pass.
SLOW_ROW_S = 30.0
CACHE_FILE = "queue-bookkeeping-cache.json"
#: Entries not refreshed in this long are dropped.
CACHE_RETAIN_S = 86400.0

#: In-process fallback for the cursor/cache when state_dir is unusable.
_MEM_STATE: dict[str, dict] = {}

#: What each cached outcome replays into (the sweep result's own buckets).
_BUCKET = {"plan": "planned", "never": "never_diverged",
           "refused": "refused", "unknown": "errors"}


def budget_s(settings) -> float | None:
    """``[queue] queue_bookkeeping_budget_s`` (0 or negative = unbounded), else
    DEFAULT_BUDGET_S; a malformed value falls back to the default."""
    queue = getattr(settings, "queue", None) or {}
    raw = queue.get(BUDGET_KEY)
    if raw is None:
        return DEFAULT_BUDGET_S
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_BUDGET_S
    return value if value > 0 else None


def _num(value) -> float:
    """A stored stamp as a float; anything wrongly typed reads as 0 (expired)."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


class BookkeepingPass:
    def __init__(self, settings, budget=DEFAULT_BUDGET_S, clock=None, wall=None):
        self.clock = clock or time.monotonic
        self.wall = wall or time.time
        self.budget = budget
        self.started = self.clock()
        self.deadline = None if budget is None else self.started + float(budget)
        self.step_deadline = self.deadline
        state_dir = getattr(settings, "state_dir", None)
        self.path = Path(state_dir) / CACHE_FILE if state_dir else None
        state = self._load()
        self.rows: dict = state["rows"]
        self.fails: dict = state["fetch_fail"]
        self.resume: dict = state["resume"]
        self.rot: dict = state["rot"]
        self.next_resume: dict = {}
        #: repo -> {ref: sha} taken after the pass's fetch (bookkeeping_tips);
        #: its presence is what switches a repo's rows to snapshot-keyed caching.
        self.snaps: dict = {}
        #: read-only git answers shared by the pass's rows (queue git_memo)
        self.memo: dict = {}
        self.row_suffix = None    # snapshot mode: d -> extra fingerprint text
        self.step_stats: dict = {}
        self.cut = 0              # rows a deadline-killed git call deferred
        self.finished: set[str] = set()
        self.seen: set[str] = set()
        self.checked = self.cached = self.deferred = 0
        self.slow: set[str] = set()

    # -- persistence ---------------------------------------------------------

    def _load(self) -> dict:
        empty = {"rows": {}, "fetch_fail": {}, "resume": {}, "rot": {}}
        data = _MEM_STATE.get(str(self.path)) if self.path else None
        if self.path is not None:
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                pass
        if not isinstance(data, dict):
            return empty
        got = {k: (data.get(k) if isinstance(data.get(k), dict) else {})
               for k in empty}
        # Valid JSON of the wrong shape reads as absent, entry by entry.
        got["rows"] = {k: v for k, v in got["rows"].items() if isinstance(v, dict)}
        got["fetch_fail"] = {k: v for k, v in got["fetch_fail"].items()
                             if isinstance(v, dict)}
        got["resume"] = {k: v for k, v in got["resume"].items()
                         if isinstance(v, str)}
        got["rot"] = {k: int(v) for k, v in got["rot"].items()
                      if isinstance(v, (int, float)) and v >= 0}
        return got

    def save(self) -> None:
        """Persist the cursor, the cache (pruned to rows this pass saw and to
        CACHE_RETAIN_S) and the fetch backoff. Fail-soft: a write error leaves
        the in-process copy, which still rotates."""
        now = self.wall()
        self.rows = {k: v for k, v in self.rows.items()
                     if k in self.seen and isinstance(v, dict)
                     and now - _num(v.get("at")) < CACHE_RETAIN_S}
        if self.path is None:
            return
        state = {"rows": self.rows, "fetch_fail": self.fails,
                 "resume": self.resume_state(), "rot": self.rot}
        _MEM_STATE[str(self.path)] = state
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=str(self.path.parent),
                                       prefix=self.path.stem + ".", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(json.dumps(state))
                os.replace(tmp, self.path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except OSError:
            pass

    # -- budget --------------------------------------------------------------

    def begin_step(self, share: float = 1.0) -> None:
        """Start a step whose network work may use at most `share` of what is
        LEFT of the pass budget (measured from now, so an earlier step or the
        prefetch round never leaves a later step a deadline already behind it).
        The sweep gives step (a) half when step (b) is also on, so (a) can
        never consume the whole budget and starve (b); (b) - or a lone (a) -
        gets the full pass deadline, so time (a) leaves unused flows on."""
        if self.deadline is None:
            self.step_deadline = None
            return
        now = self.clock()
        self.step_deadline = now + max(0.0, self.deadline - now) * share

    def remaining(self) -> float | None:
        """Seconds left to the current step's deadline (None = unbounded)."""
        if self.step_deadline is None:
            return None
        return max(0.0, self.step_deadline - self.clock())

    @contextlib.contextmanager
    def clamp(self):
        """Every git call inside the block is capped at what is left of the
        step's budget (store.call_deadline), so a 60s fetch can no longer
        overrun a pass by a minute: the call is killed at the budget and the
        row is deferred, not mis-recorded. The block also shares the pass's
        read-only git memo, so N rows of a repo ask git its repo-level
        questions once."""
        from directive_queue_mcp import git_memo, store
        with store.call_deadline(self.remaining()), git_memo.scope(self.memo):
            yield

    def finish_step(self, step: str) -> None:
        """The step ran to its end: its saved cursor is now this pass's own
        (next_resume, or none when nothing was deferred). A step that did not
        finish - it raised, or its flag is off - keeps its previous cursor.
        Also advances the step's rotation count (passes since the last pass
        that deferred nothing) for the `rotation_complete_in` log field."""
        self.finished.add(step)
        done = step not in self.next_resume
        passes = self.rot.get(step, 0) + 1
        self.rot[step] = 0 if done else passes
        st = self.step_stats.setdefault(step, {"checked": 0, "deferred": 0})
        if done:
            st["rotation"] = str(passes)
        elif st["checked"] > 0:
            st["rotation"] = "~%d" % (passes + math.ceil(st["deferred"] / st["checked"]))
        else:
            st["rotation"] = "?"

    def resume_state(self) -> dict:
        kept = {k: v for k, v in self.resume.items() if k not in self.finished}
        return {**kept, **self.next_resume}

    def spent(self) -> bool:
        return self.step_deadline is not None and self.clock() >= self.step_deadline

    def over_budget(self, repo: str) -> bool:
        """Network work for this repo is off the table for the rest of the pass:
        the budget is spent, or one of its measurements already ran slow."""
        return self.spent() or repo in self.slow

    def elapsed(self) -> float:
        return self.clock() - self.started

    def timed(self, repo: str, seconds: float, step: str | None = None) -> None:
        """Account one network measurement."""
        self.checked += 1
        if step:
            self.step_stats.setdefault(step, {"checked": 0, "deferred": 0})[
                "checked"] += 1
        if seconds > SLOW_ROW_S:
            self.slow.add(repo)

    def defer(self, step: str, repo: str, file: str) -> None:
        """A row left unchecked: the first one per step is next pass's start."""
        self.deferred += 1
        self.step_stats.setdefault(step, {"checked": 0, "deferred": 0})[
            "deferred"] += 1
        self.next_resume.setdefault(step, f"{repo}/{file}")

    @contextlib.contextmanager
    def row(self, step: str, repo: str, file: str):
        """Per-row guard for a measurement. A git call killed at the budget
        (TimeoutExpired - the call_deadline clamp has a 2s floor, so one can
        straddle the deadline) defers THIS row - never recorded, never cached -
        and the pass goes on or ends cleanly. Yields a handle: `.hit` says the
        row was cut; `.defer()` cuts it by hand (a verdict the budget ended)."""
        cut = _Cut(self, step, repo, file)
        try:
            yield cut
        except subprocess.TimeoutExpired:
            cut.defer()

    def result(self) -> dict:
        """The pass's counters, merged into the sweep result as out["pass"]."""
        return {"checked": self.checked, "cached": self.cached,
                "deferred": self.deferred, "cut": self.cut, "elapsed_s": round(self.elapsed(), 1),
                "budget_s": self.budget, "budget_hit": self.budget_hit,
                "resume": self.resume_state(),
                "candidates": {k: v.get("candidates", 0)
                               for k, v in self.step_stats.items()},
                "rotation_complete_in": {k: v["rotation"]
                                         for k, v in self.step_stats.items()
                                         if "rotation" in v}}

    def summary(self, skipped: int) -> str:
        """The one summary line per pass. candidates= is what each step was
        offered (0 = nothing to measure, or the step's flag is off - a pass
        that logs checked=0 deferred=0 now says which); rotation_complete_in=
        is the passes a full visit of the step takes (~N = estimated, still
        rotating; plain N = this pass completed it)."""
        res = self.result()
        budget = "unbounded" if self.budget is None else f"{self.budget:g}s"
        pairs = lambda d: ",".join(f"{k}:{v}" for k, v in sorted(d.items())) or "none"  # noqa: E731
        return (f"bookkeeping sweep: checked={self.checked} cached={self.cached} "
                f"deferred={self.deferred} cut={self.cut} skipped={skipped} "
                f"elapsed={self.elapsed():.1f}s budget={budget} "
                f"budget_hit={'yes' if self.budget_hit else 'no'} "
                f"candidates={pairs(res['candidates'])} "
                f"rotation_complete_in={pairs(res['rotation_complete_in'])}"
                + (f" resume={self.resume_state()}" if self.resume_state() else ""))

    @property
    def budget_hit(self) -> bool:
        return self.deferred > 0

    # -- row cache -----------------------------------------------------------

    def lookup(self, step: str, repo: str, file: str, fp: str) -> dict | None:
        entry = self.rows.get(f"{step}:{repo}/{file}")
        if not isinstance(entry, dict) or entry.get("fp") != fp:
            return None
        if 0 <= self.wall() - _num(entry.get("at")) < _num(entry.get("ttl")):
            return entry
        return None

    def record(self, step: str, repo: str, file: str, fp: str, kind: str,
               ttl: float, msg: str = "") -> None:
        self.rows[f"{step}:{repo}/{file}"] = {
            "fp": fp, "at": self.wall(), "ttl": ttl, "kind": kind, "msg": msg}

    def replay(self, entry: dict, out: dict) -> None:
        """Re-emit a cached answer into the result - no git, no log line (the
        first measurement logged it). A plan stays in `planned`, a refusal in
        `refused`: the caller still sees every row the sweep knows about."""
        self.cached += 1
        bucket = _BUCKET.get(entry.get("kind"))
        if bucket:
            out[bucket].append(entry.get("msg", ""))

    # -- fetch-failure backoff -----------------------------------------------

    def fetch_backoff(self, repo: str) -> str | None:
        """The recorded error when this repo's fetch failed inside the backoff
        window, else None."""
        fail = self.fails.get(repo)
        if isinstance(fail, dict) and \
                0 <= self.wall() - _num(fail.get("at")) < FETCH_FAIL_TTL_S:
            return str(fail.get("err", "failed"))
        return None

    def note_fetch(self, repo: str, err: str | None) -> None:
        if err is None:
            self.fails.pop(repo, None)
        else:
            self.fails[repo] = {"at": self.wall(), "err": err}

    def gate(self, step: str, fp: str, repo: str, file: str, out: dict,
             fetch_cache: dict) -> str | None:
        """The shared head of every (a)/(b) network row. "cached" when a
        still-valid answer was replayed, "deferred" when the budget is spent
        (the row is left for the next pass), else None - measure it. A repo
        whose fetch is already known failed costs nothing to skip, so it is
        never deferred."""
        entry = self.lookup(step, repo, file, fp)
        if entry is not None:
            self.replay(entry, out)
            return "cached"
        free = fetch_cache.get(repo) is False or self.fetch_backoff(repo) is not None
        if self.over_budget(repo) and not free:
            self.defer(step, repo, file)
            return "deferred"
        return None

    # -- ordering ------------------------------------------------------------

    def order(self, step: str, rows: list, key, fp) -> list:
        """The step's visiting order. With no cursor: the scan's own order. With
        a cursor (a rotation is under way): rows sorted by name - a STABLE order,
        the scan's own being dispatch priority and age, which reshuffles every
        pass and let a cursor label skip rows - rotated to the first name at or
        after the cursor (so a cursor whose row vanished still resumes in the
        right place). Either way rows whose cached answer is still valid come
        first (they cost nothing), the network rows after. `key(d)` ->
        (repo, file); `fp(d)` -> fingerprint."""
        names = [key(d) for d in rows]
        for repo, file in names:
            self.seen.add(f"{step}:{repo}/{file}")
        pairs = list(zip(rows, names))
        resume = self.resume.get(step)
        if resume:                      # a cursor means a rotation is under way
            pairs.sort(key=lambda p: f"{p[1][0]}/{p[1][1]}")
            labels = [f"{repo}/{file}" for _, (repo, file) in pairs]
            at = bisect.bisect_left(labels, resume)
            if at < len(pairs):
                pairs = pairs[at:] + pairs[:at]
        self.step_stats.setdefault(step, {"checked": 0, "deferred": 0})[
            "candidates"] = len(pairs)
        free = [d for d, (repo, file) in pairs if self.lookup(step, repo, file, fp(d))]
        free_ids = {id(d) for d in free}
        return free + [d for d, _ in pairs if id(d) not in free_ids]

    def keyed(self, repo: str) -> bool:
        """This repo's rows are keyed on a ref snapshot taken after its fetch."""
        return repo in self.snaps

    def ttl_stable(self, repo: str) -> float:
        """TTL for a settled answer (not merged / would-act / never diverged)."""
        return KEYED_TTL_S if self.keyed(repo) else NEGATIVE_TTL_S

    def ttl_positive(self, repo: str) -> float:
        return KEYED_TTL_S if self.keyed(repo) else POSITIVE_TTL_S


class _Cut:
    def __init__(self, pass_, step, repo, file):
        self.pass_, self.where, self.hit = pass_, (step, repo, file), False

    def defer(self) -> None:
        if not self.hit:
            self.hit = True
            self.pass_.cut += 1
            self.pass_.defer(*self.where)


def fetched(seams, repo: str, cache: dict, log, out, pass_=None, row=None) -> bool:
    """The once-per-repo-per-tick fetch both (a) and (b) share. A fetch that
    fails logs one line and skips that repo's rows - the sweep never guesses
    from a stale ref. A failure is also remembered across passes
    (FETCH_FAIL_TTL_S): a dead remote costs one fetch timeout per backoff
    window, not one per pass.

    The fetch runs under the pass's git deadline (pass_.clamp), so it cannot
    outlast the budget. A failure the budget itself caused (the pass is spent
    when the fetch returns) is not the remote's fault: it is not remembered,
    not cached and not logged as a failed fetch - the row (`row` =
    (step, file)) is deferred and the repo retried next pass."""
    if repo not in cache:
        prior = pass_.fetch_backoff(repo) if pass_ is not None else None
        if prior is not None:
            cache[repo] = False
            log(f"bookkeeping: fetch for {repo} failed recently ({prior}); "
                "backing off, skipping its rows")
            out["skipped"].append(f"{repo}: fetch backing off ({prior})")
            return False
        try:
            if pass_ is not None:
                from directive_queue_mcp import git_memo
                try:
                    with pass_.clamp():
                        err = seams.fetch(seams.repo_root(repo))
                finally:    # the refs may have moved even when the fetch raised
                    git_memo.forget(pass_.memo, seams.repo_root(repo))
            else:
                err = seams.fetch(seams.repo_root(repo))
        except Exception as exc:                                    # noqa: BLE001
            err = f"{type(exc).__name__}: {exc}"
        if err is not None and pass_ is not None and pass_.spent():
            if row is not None:
                pass_.defer(row[0], repo, row[1])
            return False                # cut by the budget, not a verdict on the remote
        cache[repo] = err is None
        if pass_ is not None:
            pass_.note_fetch(repo, err)
        if err is not None:
            log(f"bookkeeping: fetch failed for {repo} ({err}); skipping its rows")
            out["skipped"].append(f"{repo}: fetch failed ({err})")
    return cache[repo]
