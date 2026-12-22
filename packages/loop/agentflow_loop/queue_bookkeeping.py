"""The tick's deterministic queue bookkeeping (Queue_Bookkeeping_Tick_Directive).

Four kinds of queue bookkeeping need no judgment and no model, yet each used
to wait on a person or an overseer beat (measured 2026-10-06):

  (a) merged -> Done        [queue] bookkeeping_done
  (b) finished branch -> Review   [queue] bookkeeping_review
  (c) transient Blocked -> requeue  [queue] bookkeeping_requeue
      (a repeat of the same cause escalates to the install's overseer by
      mail, once per cause per day; the row stays Blocked either way)
  (d) dispatch-ready Draft -> Queued  [queue] bookkeeping_draft
      (queue_bookkeeping_draft: mechanical filters, the approve path's
      lint gate, an optional per-pass cap; promotion stops at Queued and
      a gated-but-ready row digests to the overseer once per repo per
      day)

Every flag defaults off, and each has a ``<flag>_dry_run`` sibling that
defaults true: with the flag on and the dry-run on, the step only logs
``bookkeeping (x) would ...: <repo>/<file> (<evidence>)`` through the tick's
``_log`` and returns the plan. Only ``<flag>_dry_run = false`` writes.

SRP split: classification and planning are pure over the row data and the
injected seams; the tick passes in the real deps/service verbs through
``default_seams``. The writes themselves are the queue's own verbs -
``service.mark_done`` for (a), ``deps.set_status`` for (b) and (c) - so every
refusal the service already knows how to make stays a refusal: a merged-gate
miss, an unpushed branch (remote_review_tip), the delegate requeue bounds
(_delegate_requeue_check: cause in the note, no reassignment, once an hour
per directive). A refusal is logged and counted, never retried in the same
tick, never worked around with a different verb.

Bounded pass (Bookkeeping_Sweep_Bounded, 2026-11-18). Steps (a) and (b) pay a
network cost per row, so an unbounded pass once hung the tick for 2400s. The
pass has a wall-clock budget (``[queue] queue_bookkeeping_budget_s``, default
DEFAULT_BUDGET_S) checked BEFORE each measurement, plus:

  - a rotation cursor: the first row a spent budget left unchecked is where
    the next pass resumes (``<state_dir>/queue-bookkeeping-cache.json``, an
    in-process copy when the write fails; bookkeeping_pass.py);
  - a row cache keyed on the row's fingerprint (status, branch, base, status
    log): a row already measured and unchanged is replayed at zero cost;
  - a repo whose fetch failed is not re-fetched for FETCH_FAIL_TTL_S, and a
    repo whose single measurement ran past SLOW_ROW_S is skipped for the pass;
  - cached rows are replayed first, network rows after, and one summary line
    per pass says what was checked, cached and deferred.

Coverage (Bookkeeping_Sweep_Coverage, 2026-12-03). The bound above kept the pass
safe but it still covered 1-7 of ~170 rows a pass: every row re-fetched its
target and branch itself, re-scanned the workspace to find its own file, and
its cached answer expired (300s) before the next pass (30-60 min). Now each
repo is fetched ONCE and snapshotted once per pass (bookkeeping_tips, repos in
parallel), a row is measured on that fetch (no per-row fetch, no re-scan), and
its answer is keyed on the git facts it read, so an unchanged row replays free
across passes. Every git call carries the pass's deadline, and the summary line
adds candidates= and rotation_complete_in=.

Nothing about WHAT is decided changes: the same evidence, the same verbs, the
same refusals. A deferred row is simply measured on a later pass; step (c)
makes no network call and always runs in full.
"""

from __future__ import annotations

import hashlib
import re
from directive_queue_mcp import config as queue_config
from directive_queue_mcp import queue_block
from agentflow_loop import bookkeeping_escalations, death_classifier
from agentflow_loop import bookkeeping_pass as bpass
from agentflow_loop import bookkeeping_tips as btips
from agentflow_loop import queue_bookkeeping_draft
from agentflow_loop.bookkeeping_pass import fetched as _fetched
from agentflow_loop.queue_bookkeeping_seams import default_seams
from agentflow_loop.run_alive import run_alive

DONE_FLAG, REVIEW_FLAG, REQUEUE_FLAG = (
    "bookkeeping_done", "bookkeeping_review", "bookkeeping_requeue")
DRAFT_FLAG = queue_bookkeeping_draft.DRAFT_FLAG
FLAGS = (DONE_FLAG, REVIEW_FLAG, REQUEUE_FLAG, DRAFT_FLAG)

#: The tick's own queue actor, the same name deps.set_status stamps every
#: queue write with (deps.ACTOR). service.mark_done takes it explicitly. It is
#: not a human and never acts as one: on installs that name it under
#: ``[queue] delegates`` with ``delegate = true`` the delegate envelope bounds
#: every write below; on installs that do not, every write is refused and
#: logged - fail closed either way.
ACTOR = queue_block.AUTO_RETRY_ACTOR   # the seams module reads the same name

#: Step (a) and (b) candidate statuses.
DONE_STATUSES = ("Review", "Blocked", "Queued")
REVIEW_STATUSES = ("Queued", "Approved")

#: Step (c)'s transient-death table: causes that clear by themselves - the
#: Windows hard-link cap (os error 1142), a ``uv sync`` setup failure, a
#: budget pause, a daily-quota pause, every death-classifier cause whose
#: policy is a bounded requeue (death_classifier.requeue_markers), and the
#: nightly host reboot boot_reconcile records as ``host shutdown/reboot``.
#: Anything unclassified, anything carrying a refusal marker, any
#: human-written block and any deploy-phase row moves nothing.
TRANSIENT_CAUSES = ("os error 1142", "uv sync --frozen exited", "budget paused",
                    "daily quota") \
    + death_classifier.requeue_markers() \
    + ("host shutdown/reboot", "lost-spawn")


def _label(d) -> str:
    return (getattr(d, "queue_label", "") or "").strip()


def _cands(directives, statuses) -> list:
    """Rows a network step may measure: status, repo, queue name, branch."""
    return [d for d in directives
            if _label(d) in statuses and getattr(d, "repo", None)
            and _file(d) and _branch(d)]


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
    """The repos the sweep never offers a write for: the queue's own
    PROTECTED_REPOS floor plus the install's protected list - the same union
    auto_approve checks before any service call."""
    return frozenset(getattr(settings, "protected", ()) or ()) | set(
        queue_config.PROTECTED_REPOS)


# --- classification, pure over the row --------------------------------------


def _blocked_note(queue_log) -> str | None:
    """The cause on the row's last status-log entry - the text after the
    final ` — ` - accepted only when that entry is a `-> Blocked` and was not
    written by a human. None for anything else: a non-block last entry is not
    this sweep's row, and a human's block is a judgment - it stands."""
    log = tuple(queue_log or ())
    if not log:
        return None
    last = str(log[-1]).lstrip("- ")
    if "→ Blocked" not in last:
        return None
    parts = last.split(" · ")
    actor = parts[1].removesuffix(" (delegated)").strip() if len(parts) > 1 else ""
    if actor in queue_block.HUMAN_ACTORS or actor.startswith("robert-claude"):
        return None                      # a human's block is a judgment - it stands
    cause = last.rsplit(" — ", 1)[-1].strip()
    return cause.split("; started", 1)[0].strip()


def _transient_cause(queue_log) -> str | None:
    """The classified transient cause on the row's last status-log entry, or
    None - `_blocked_note`'s guarded block cause, refused when it carries a
    refusal marker (a diagnosed refusal re-dies the same way) and accepted
    only when it names a transient class in TRANSIENT_CAUSES."""
    cause = _blocked_note(queue_log)
    if cause is None:
        return None
    if any(marker in cause for marker in queue_block._REFUSAL_MARKERS):
        return None                      # a diagnosed refusal re-dies the same way
    if any(marker in cause for marker in TRANSIENT_CAUSES):
        return cause
    return None


def _gated_cause(seams, d, repo: str, file: str, queue_log, workspace) -> tuple | None:
    """(key, note) for a gate-cause block, or None. `note` is None when the
    gate is still unmet - no requeue is owed, but the key still feeds the
    caller's `_repeated` guard (a re-death there already spent its retry).

    Beside `_transient_cause` - same `_blocked_note` guard (a human's block
    stands) but NO refusal-marker check: a `preflight:` note exists because
    the sandbox refused the directive's commands, so it names them. A last
    `-> Blocked` note beginning `preflight:` requeues once, when
    preflight.needs on the current file text is empty; one naming unmet
    dependencies ("Depends on", "dependency ...") requeues once, when the
    row's declared `Depends on` gate now reads clear. A row whose check
    cannot run - unreadable file, no queue state, no declared Depends on for
    gates.unmet to evaluate - is left alone, never guessed at."""
    cause = _blocked_note(queue_log)
    if cause is None:
        return None
    if cause.startswith("preflight:"):
        need = cause[len("preflight:"):].strip()
        if not need:
            return None                  # an empty need keys nothing - left alone
        try:
            missing = seams.preflight_needs(
                seams.read_text(getattr(d, "path", None)), repo)
        except Exception:                                           # noqa: BLE001
            return None                  # check cannot run - the row is left alone
        if missing:
            return need, None            # still gated - the repeat guard applies
        # The written note embeds `need` verbatim, so it doubles as the
        # repeat guard's match key for this cause. It must also satisfy the
        # delegate requeue check (_delegate_requeue_check): a Blocked note
        # naming a refused command - which a `preflight:` note always does -
        # requires the requeue note to differ from it AND say "instead" what
        # changed, or the write is refused and the row stays Blocked forever.
        return need, f"preflight re-checked clear - requeue instead (was: {need})"
    low = cause.lower()
    if "depends on" not in low and "dependenc" not in low:
        return None
    try:
        state = queue_block.parse(
            seams.read_text(getattr(d, "path", None)) or "")
        unmet = seams.gates_unmet(repo, state, workspace, file) \
            if state is not None and state.depends_on else None
    except Exception:                                               # noqa: BLE001
        return None
    if unmet is None:
        return None                      # nothing declared to check - left alone
    if unmet:
        return cause, None               # still gated - the repeat guard applies
    # Same delegate-check contract as the preflight note: differ from the
    # blocked note and say "instead" - a depends-on block can itself name a
    # refused command, and the check applies whenever it does.
    return cause, f"depends-on re-checked met - requeue instead (was: {cause})"


def _repeated(queue_log, key: str, *, gated: bool = False) -> bool:
    """Did this row's cause already ride a requeue? A repeat is a
    tick/delegate `Blocked -> Queued` entry whose note names the same cause
    (the key), or any entry carrying the once-only AUTO_RETRY_MARKER - the
    roadblock cause-fix sweep spends it too. Either way the row's one
    automatic retry is spent: it stays Blocked and escalates instead. Any
    actor's requeue entry counts, not just the tick's or a delegate's: a
    human's manual requeue spends the same one retry, conservatively.

    The key is matched on word boundaries inside the entry's note field
    (the text after `→ Queued — `), not as a bare substring of the whole
    log line - a timestamp or actor can never satisfy it, and a marker
    embedded mid-token in unrelated text cannot either. A gated key (the
    full preflight need or depends-on note) lives only inside the prior
    note's trailing `(was: ...)` clause, so `gated=True` keeps that clause
    in the haystack; a transient marker key must NOT match there - a prior
    gated requeue's `(was: ...)` quoting some other block's text is a
    different cause, not a spent retry for this one."""
    bound = re.compile(r"(?<!\w)" + re.escape(key) + r"(?!\w)")
    was_clause = re.compile(r"\s*\(was:.*\)\s*$")
    # service.set_status joins the `; under delegate.<rule>` audit tag onto
    # the note's tail - AFTER a "(was: ...)" clause - so strip the tag(s)
    # first or the was_clause $ never matches the production note shape.
    delegate_tag = re.compile(r"(?:\s*;\s*under delegate\.[^;]*)+\s*$")
    for entry in queue_log:
        entry = str(entry)
        if queue_block.AUTO_RETRY_MARKER in entry:
            return True
        if "Blocked → Queued" not in entry:
            continue
        note = entry.partition("→ Queued")[2].partition(" — ")[2] \
            or entry.partition("→ Queued")[2]
        bare = was_clause.sub("", delegate_tag.sub("", note))
        haystacks = (note,) if gated else (bare,)
        if any(bound.search(hay) for hay in haystacks):
            return True
    return False


def _deploy_phase(d, file: str) -> bool:
    """A row whose work IS a deploy (title or filename says so): deploys are
    Robert's under the merge rules, so the sweep never requeues one - it
    stays Blocked for a human whatever its cause classified as."""
    text = f"{getattr(d, 'title', '') or ''} {file}"
    return "deploy" in text.lower()


def _live_run(last_runs: dict, seams, repo: str, file: str) -> bool:
    """running_count's own liveness read: this install's run record for the
    row, alive only when its recorded pid is. A sibling install's record is a
    run we cannot see, so it never counts as live here."""
    run = last_runs.get((str(repo).lower(), file.lower()))
    try:
        return bool(run) and run_alive(run, pid_check=seams.pid_alive)
    except (TypeError, ValueError):
        return False


def _call(out, log, verb, repo: str, file: str, wrote: list, what: str) -> str | None:
    """One queue verb call with the sweep's discipline: a refusal is logged
    and counted, never retried this tick; an exception is recorded the same
    way; a success lands in `wrote`. Returns the refusal text (None on
    success) so the caller can remember it."""
    try:
        result = verb(repo, file)
    except Exception as exc:                                        # noqa: BLE001
        result = {"error": f"{type(exc).__name__}: {exc}"}
    if "error" in (result or {}):
        log(f"bookkeeping {what} refused: {repo}/{file}: {result['error']}")
        out["refused"].append(f"{repo}/{file}: {result['error']}")
        return str(result["error"])
    wrote.append(f"{repo}/{file}")
    return None


def _fp(d, dry_run: bool, pass_=None) -> str:
    """The row's fingerprint: everything the (a)/(b) decision reads off the row
    itself. A status write, a new branch, a base change or any new status-log
    entry changes it, so a cached answer is never replayed for a row that
    moved; the dry-run flag is in it so flipping a flag to live never replays
    a dry-run plan."""
    log = tuple(getattr(d, "queue_log", ()) or ())
    raw = "|".join((_label(d), str(_branch(d)), str(getattr(d, "base_branch", "")),
                    str(len(log)), str(log[-1]) if log else "", str(bool(dry_run))))
    suffix = getattr(pass_, "row_suffix", None)
    if suffix is not None:               # snapshot mode: key on the git facts too
        raw += suffix(d)
    return hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()[:16]


def _gate(pass_, step: str, d, repo: str, file: str, dry_run: bool, out,
          fetch_cache: dict):
    """(verdict, fp) for one (a)/(b) network row - see BookkeepingPass.gate."""
    fp = _fp(d, dry_run, pass_)
    return pass_.gate(step, fp, repo, file, out, fetch_cache), fp


# --- the three steps --------------------------------------------------------


def _merged_done(settings, directives, protected, dry_run, log, seams,
                 fetch_cache, out, pass_) -> None:
    """(a) After `git fetch`, merged rows go Done.

    Candidates: Review/Blocked/Queued rows with a recorded branch, never a
    protected repo. A row qualifies only when its merge verdict reads
    "merged" (the same evidence the landed probe uses) AND its branch
    actually diverged - a tip on the base's first-parent chain is a main
    commit, the Queue_Dependencies zero-commit close, and goes in
    `never_diverged` instead. The write is service.mark_done's, never a
    direct status write. Bounded by the pass (bookkeeping_pass): cached rows
    replay free, a spent budget defers the rest to the next pass."""
    for d in pass_.order("a", _cands(directives, DONE_STATUSES),
                         lambda x: (x.repo, _file(x)),
                         lambda x: _fp(x, dry_run, pass_)):
        repo, file, branch = d.repo, _file(d), _branch(d)
        if repo in protected:
            out["skipped"].append(f"{repo}/{file}: protected repo")
            continue
        verdict, fp = _gate(pass_, "a", d, repo, file, dry_run, out, fetch_cache)
        if verdict is not None:
            continue
        if not _fetched(seams, repo, fetch_cache, log, out, pass_, ("a", file)):
            continue
        t0 = pass_.clock()
        with pass_.row("a", repo, file) as cut:
            with pass_.clamp():
                kind, sha, reason = btips.evidence_of(seams, d, repo, file)
            if kind == "unknown" and pass_.spent():
                cut.defer()             # cut by the budget, not a verdict
        if cut.hit:
            continue
        pass_.timed(repo, pass_.clock() - t0, "a")
        if kind == "unknown":
            # An unverifiable merge state moves nothing: log the reason and
            # leave the row for a tick that can measure - the tick's landed
            # probe holds the same line.
            msg = (f"merge evidence unknown for {repo}/{file}: "
                   f"{reason or 'unmeasurable'}")
            out["errors"].append(msg)
            pass_.record("a", repo, file, fp, "unknown", bpass.NEGATIVE_TTL_S, msg)
            continue
        if kind != "merged":
            pass_.record("a", repo, file, fp, "noop", pass_.ttl_stable(repo))
            continue
        repo_root = seams.repo_root(repo)
        with pass_.row("a", repo, file) as cut, pass_.clamp():
            into = seams.done_target(repo_root, getattr(d, "base_branch", None))
            on_main = seams.tip_on_main(repo_root, branch, into)
        if cut.hit:
            continue
        if on_main:
            out["never_diverged"].append(f"{repo}/{file}")
            pass_.record("a", repo, file, fp, "never", pass_.ttl_positive(repo),
                         f"{repo}/{file}")
            log(f"bookkeeping (a) never diverged: {repo}/{file} "
                f"({branch} tip is a {into} commit - no work to mark Done)")
            continue
        if dry_run:
            line = (f"bookkeeping (a) would mark Done: {repo}/{file} "
                    f"(merged at {sha or 'proven'})")
            log(line)
            out["planned"].append(line)
            pass_.record("a", repo, file, fp, "plan", pass_.ttl_positive(repo), line)
            continue
        err = _call(out, log, seams.mark_done, repo, file, out["done"],
                    "(a) mark_done")
        if err is not None:
            pass_.record("a", repo, file, fp, "refused", bpass.NEGATIVE_TTL_S,
                         f"{repo}/{file}: {err}")


def _finished_review(settings, directives, last_runs, protected, dry_run, log,
                     seams, fetch_cache, out, pass_) -> None:
    """(b) Finished branch, no live run: Queued/Approved -> Review.

    Candidates: Queued or Approved rows whose branch has commits ahead of
    `origin/<base>` (the remote-tracking ref after the same per-repo fetch)
    and no live run. The unpushed-branch case is the verb's own refusal
    (remote_review_tip) - the safety net, deliberately not duplicated here.
    Bounded and cached like (a); the live-run check stays outside the cache
    (a run starting or dying is never replayed)."""
    for d in pass_.order("b", _cands(directives, REVIEW_STATUSES),
                         lambda x: (x.repo, _file(x)),
                         lambda x: _fp(x, dry_run, pass_)):
        status = _label(d)
        repo, file, branch = d.repo, _file(d), _branch(d)
        if repo in protected:
            out["skipped"].append(f"{repo}/{file}: protected repo")
            continue
        if _live_run(last_runs, seams, repo, file):
            continue                    # a live run owns this row's verdict
        verdict, fp = _gate(pass_, "b", d, repo, file, dry_run, out, fetch_cache)
        if verdict is not None:
            continue
        if not _fetched(seams, repo, fetch_cache, log, out, pass_, ("b", file)):
            continue
        t0 = pass_.clock()
        repo_root = seams.repo_root(repo)
        ahead, failed = None, False
        with pass_.row("b", repo, file) as cut, pass_.clamp():
            into = seams.done_target(repo_root, getattr(d, "base_branch", None))
            base_ref = seams.into_ref(repo_root, into)
            if base_ref is not None:    # else: no fetched base ref to measure against
                try:
                    ahead = seams.ahead(repo_root, branch, base_ref)
                except Exception:                                    # noqa: BLE001
                    ahead, failed = None, True  # unmeasurable: no work, no write
            if failed and pass_.spent():
                cut.defer()             # cut by the budget, not a verdict
        if cut.hit:
            continue
        pass_.timed(repo, pass_.clock() - t0, "b")
        if not ahead or ahead <= 0:
            pass_.record("b", repo, file, fp, "noop",
                         bpass.NEGATIVE_TTL_S if failed else pass_.ttl_stable(repo))
            continue
        if dry_run:
            line = (f"bookkeeping (b) would set Review: {repo}/{file} "
                    f"({branch} is {ahead} commit(s) ahead of {base_ref})")
            log(line)
            out["planned"].append(line)
            pass_.record("b", repo, file, fp, "plan", pass_.ttl_positive(repo), line)
            continue
        err = _call(out, log,
                    lambda r, f: seams.set_status(r, f, "Review", status),
                    repo, file, out["reviewed"], "(b) set Review")
        if err is not None:
            pass_.record("b", repo, file, fp, "refused", bpass.NEGATIVE_TTL_S,
                         f"{repo}/{file}: {err}")


def _transient_requeue(settings, directives, protected, dry_run, log, seams,
                       out, now) -> None:
    """(c) Transient-death Blocked rows requeue once an hour.

    The row's last status-log entry classifies through TRANSIENT_CAUSES (the
    four literals, every death-classifier requeue cause, the nightly reboot)
    or through the two gated causes - a `preflight:` block whose
    preflight.needs is now empty, a dependency block whose declared
    `Depends on` gate is now met. Unclassified causes, refusal markers,
    human-written blocks, protected repos and deploy-phase rows move
    nothing. A row whose log already shows a requeue of the same cause (or
    the once-only auto-retry marker) is a repeat: it stays Blocked, lands in
    out["escalate"] and mails the overseer once per cause per day. The write
    is the existing delegate path - set_status Blocked -> Queued with the
    cause in the note - whose _delegate_requeue_check already enforces the
    cooldown, the note requirement and no reassignment."""
    workspace = getattr(settings, "workspace", None) or queue_config.WORKSPACE_ROOT
    for d in directives:
        if _label(d) != "Blocked":
            continue
        repo, file = getattr(d, "repo", None), _file(d)
        if not repo or not file:
            continue
        if repo in protected:
            out["skipped"].append(f"{repo}/{file}: protected repo")
            continue
        if _deploy_phase(d, file):
            out["skipped"].append(f"{repo}/{file}: deploy-phase row")
            continue
        queue_log = getattr(d, "queue_log", ()) or ()
        cause = _transient_cause(queue_log)
        gated = False
        if cause is not None:
            # The matched marker is the repeat key: the cause text itself
            # varies between deaths of a kind, the marker does not.
            key = next(m for m in TRANSIENT_CAUSES if m in cause).strip()
            note = f"bookkeeping requeue: {cause}"
        else:
            found = _gated_cause(seams, d, repo, file, queue_log, workspace)
            if found is None:
                continue
            key, note = found
            cause = _blocked_note(queue_log)
            gated = True
        # The repeat guard runs even on a still-unmet gate: a re-death on
        # the same gated cause spent its retry - "same repeat guard applies".
        if _repeated(queue_log, key, gated=gated):
            line = f"bookkeeping (c) repeat: {repo}/{file} ({cause})"
            log(line)
            out["escalate"].append(f"{repo}/{file} ({cause})")
            if dry_run:
                # The dry-run contract covers the escalation's effects too:
                # no mail, no bookkeeping-escalations.json write - the row
                # is only reported, exactly like a would-requeue.
                line = (f"bookkeeping (c) would mail overseer: "
                        f"{repo}/{file} ({cause})")
                log(line)
                out["planned"].append(line)
            else:
                bookkeeping_escalations.send_once(
                    settings, seams, repo, file, cause, key, now, log)
            continue
        if note is None:
            continue                    # gate still unmet, retry unspent
        if dry_run:
            line = f"bookkeeping (c) would requeue: {repo}/{file} ({cause})"
            log(line)
            out["planned"].append(line)
            continue
        _call(out, log,
              lambda r, f: seams.set_status(r, f, "Queued", "Blocked",
                                            note=note),
              repo, file, out["requeued"], "(c) requeue")


def sweep(settings, deps, directives, last_runs, now, *, log=None,
          seams=None, clock=None, wall=None) -> dict:
    """One bookkeeping pass over the scanned queue rows. The tick merges the
    returned dict into its own result under out["bookkeeping"]; every flag
    off means zero calls - the sweep returns before fetching anything.

    The pass is bounded (module docstring): `[queue] queue_bookkeeping_budget_s`
    seconds on `clock` (default time.monotonic; `wall` stamps the row cache),
    checked between measurements. Rows it does not reach are deferred and
    counted in out["pass"]; one summary line is logged per pass."""
    out = {"done": [], "reviewed": [], "requeued": [], "escalate": [],
           "never_diverged": [], "planned": [], "skipped": [], "refused": [],
           "promoted": [], "held": [], "errors": []}
    queue = getattr(settings, "queue", None) or {}
    if not any(queue.get(flag) for flag in FLAGS):
        return out
    log, protected = log or (lambda line: None), _protected(settings)
    seams = seams or default_seams(settings, deps)
    fetch_cache: dict[str, bool] = {}
    pass_ = bpass.BookkeepingPass(settings, bpass.budget_s(settings), clock, wall)
    try:
        if callable(getattr(seams, "tips", None)):
            # Snapshot mode: fetch + snapshot every candidate repo once, in
            # parallel, before any row is measured (bookkeeping_tips).
            pass_.row_suffix = btips.make_suffix(pass_, seams)
            pass_.begin_step(0.4)
            steps = (("a", DONE_STATUSES, DONE_FLAG), ("b", REVIEW_STATUSES, REVIEW_FLAG))
            btips.prefetch(pass_, seams, btips.repo_order(pass_, (
                (n, [d.repo for d in _cands(directives, st) if d.repo not in protected])
                for n, st, flag in steps if queue.get(flag))),
                fetch_cache, log, out, _fetched)
        if queue.get(DONE_FLAG):
            # (a) may spend half of what is left when (b) follows.
            pass_.begin_step(0.5 if queue.get(REVIEW_FLAG) else 1.0)
            _merged_done(settings, directives, protected,
                         queue.get(f"{DONE_FLAG}_dry_run", True),
                         log, seams, fetch_cache, out, pass_)
            pass_.finish_step("a")
        if queue.get(REVIEW_FLAG):
            pass_.begin_step(1.0)
            _finished_review(settings, directives, last_runs or {}, protected,
                             queue.get(f"{REVIEW_FLAG}_dry_run", True),
                             log, seams, fetch_cache, out, pass_)
            pass_.finish_step("b")
        if queue.get(REQUEUE_FLAG):
            _transient_requeue(settings, directives, protected,
                               queue.get(f"{REQUEUE_FLAG}_dry_run", True),
                               log, seams, out, now)
        if queue.get(DRAFT_FLAG):
            # Step (d) is local like (c): no fetches, so it sits outside the
            # network budget - its own bound is draft_promote_max.
            queue_bookkeeping_draft.run(
                settings, directives, protected,
                queue.get(f"{DRAFT_FLAG}_dry_run", True),
                log, seams, out, now)
    finally:
        # The cursor and cache persist even if a step raised: the tick reports
        # the error and the next pass still resumes where this one stopped.
        out["pass"] = pass_.result()
        log(pass_.summary(len(out["skipped"])))
        pass_.save()
    return out
