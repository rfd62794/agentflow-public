"""Stall detectors: findings out of signals the harness already records.

The Repair Detection System (Pulse_Tiered_Scheduler directive): the 2026-11-15/16
starvations were all visible in state the loop already wrote - levels.json
skip streaks, inbox trigger ages, the queue's pending-push list, the verify
ledger, the pulse summary log - but nothing read them until a human did. Each
detector here is read-only arithmetic over those existing records: nothing
writes, nothing fetches (the verify ledger is read off the remote-tracking ref
as last synced), and a signal that cannot be read simply yields no finding -
honest unknown, never a guessed stall.

doctor.checks folds the rows into checks.doctor_findings, so each finding
surfaces once through the pulse's own pulse-seen.json debounce and clears the
moment its signal clears.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from agentflow_loop import inbox
from agentflow_loop.checks import _git

#: consecutive flow queue-step skips (levels.json "dispatch_skipped") before
#: the doctor names the starvation - the same streak hard-stop findings use.
DISPATCH_SKIP_STREAK = 2

#: pending status commits older than this many flow passes are push debt -
#: flush_pending failing to publish, not a write that just landed.
QUEUE_PUSH_DEBT_PASSES = 3

#: consecutive pulse summaries whose stale-worktree count rises before the
#: worktree-creep finding fires - one fluctuating pass is noise.
WORKTREE_CREEP_PASSES = 3

#: consecutive flow passes whose watch step deferred a phase (levels.json
#: "skipped_watch"), or whose queue lane deferred rows or sweeps
#: ("maintenance_deferred"), before the doctor names it: an occasional
#: deferral is the budget doing its job, a run of them means the share never
#: reaches that work at all.
WATCH_SKIP_STREAK = 3
MAINT_SKIP_STREAK = 3

#: how far back the worktree-creep detector reads the log tail.
_LOG_TAIL_BYTES = 512 * 1024


def _levels_json(settings) -> dict:
    try:
        data = json.loads(
            (Path(settings.state_dir) / "levels.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _claude_ok(settings, now: datetime) -> bool:
    """budget_gates' claude side, read-only: the same spend picture verdict,
    without the announce/notice writes the flow's own gate performs. An
    unreadable source never gates - same rule as budget_gates itself."""
    if not getattr(settings, "budget", None):
        return True
    try:
        from agentflow_loop import spend
        picture = spend.refresh(settings, now.astimezone())
        return bool(spend.verdict(picture, "claude").get("ok", True))
    except Exception:                                                    # noqa: BLE001
        return True


def _inbox_age(settings, now: datetime, claude_ok) -> list[str]:
    """Queue-kind inbox triggers unclaimed past FALLBACK_AFTER_MIN while claude
    is not paused - the 14-hour drain starvation's exact signal. Fresh
    triggers, and old ones while the budget gate holds work, are not stalls."""
    from agentflow_loop import inbox_janitor
    from agentflow_loop.pulse_steps.pacing import FALLBACK_AFTER_MIN
    old = 0
    for path in inbox.pending(settings.inbox):
        try:
            kind = inbox.read(path).get("kind")
        except (OSError, ValueError):
            continue
        if kind not in inbox_janitor.STALE_KINDS:
            continue
        if inbox.older_than(path, now, FALLBACK_AFTER_MIN):
            old += 1
    if not old or not claude_ok(settings, now):
        return []
    return [f"inbox: {old} queue trigger(s) unclaimed past "
            f"{FALLBACK_AFTER_MIN} min - intake starved"]


def _dispatch_skip(settings) -> list[str]:
    """levels.json's dispatch_skipped streak: flow's queue lane kept out this
    many passes in a row, with the gate's own reason. Cleared by the pass that
    reaches queue maintenance (state.pop in the flow tail)."""
    rec = _levels_json(settings).get("dispatch_skipped")
    try:
        streak = int(rec.get("streak") or 0) if isinstance(rec, dict) else 0
    except (TypeError, ValueError):
        streak = 0
    if streak < DISPATCH_SKIP_STREAK:
        return []
    reason = rec.get("reason") or "unknown" if isinstance(rec, dict) else "unknown"
    return [f"dispatch: queue step skipped {streak} passes in a row "
            f"({reason}) - dispatch starved"]


def _skipped_watch(settings) -> list[str]:
    """levels.json's skipped_watch streak: flow's watch step kept deferring the
    same phase this many passes in a row - the step's budget never reaches it,
    so the rotation is not draining the debt. Cleared by the first watch that
    completes without deferrals (state.pop in flow)."""
    rec = _levels_json(settings).get("skipped_watch")
    try:
        streak = int(rec.get("streak") or 0) if isinstance(rec, dict) else 0
    except (TypeError, ValueError):
        streak = 0
    if streak < WATCH_SKIP_STREAK:
        return []
    rows = rec.get("rows") if isinstance(rec, dict) else None
    names = sorted({str(r.get("step")) for r in rows or ()
                    if isinstance(r, dict) and r.get("step")})
    what = ", ".join(names) or "phases"
    return [f"watch: {what} deferred {streak} passes in a row - "
            "the step's budget never reaches them"]


def _maintenance_deferred(settings) -> list[str]:
    """levels.json's maintenance_deferred streak: the locked queue lane's
    share kept running out mid-list. The queue-cursor ring rotates the owed
    work through the passes, so a streak is no longer the same tail starving
    - it is the share being chronically too short for the list. Cleared by
    the first maintenance pass that defers nothing."""
    rec = _levels_json(settings).get("maintenance_deferred")
    try:
        streak = int(rec.get("streak") or 0) if isinstance(rec, dict) else 0
    except (TypeError, ValueError):
        streak = 0
    if streak < MAINT_SKIP_STREAK:
        return []
    rows = rec.get("rows") if isinstance(rec, dict) else None
    sweeps = rec.get("sweeps") if isinstance(rec, dict) else None
    what = ", ".join(str(x) for x in (rows or sweeps or ())[:4]) or "work"
    return [f"queue maintenance: {what} deferred {streak} passes in a row - "
            "the lane's share never reaches them"]


def _open_verify_requests(settings) -> list | None:
    """Open verify requests as last synced - read off the remote-tracking ref
    only, never a fetch: a doctor check stays local-read-only. None when the
    ledger cannot be resolved or read (honest unknown, not a verdict)."""
    from agentflow_loop import mailbox_relay, verify_lane_requests
    from agentflow_loop.verify_ledger import REQUESTS_PATH, open_requests
    ledger = verify_lane_requests.default_ledger(settings)
    if ledger is None:
        return None
    branch = ledger.branch
    code, tip = branch.git(branch.repo, "rev-parse", "--verify", "-q", branch.ref)
    if code != 0 or not tip.strip():
        return None
    return open_requests(mailbox_relay.parse(
        branch.read(REQUESTS_PATH, tip.strip())))


def _verify_wait(settings, now_utc: datetime, open_verify) -> list[str]:
    """Verify requests still open past their own TTL: the lane's expiry pass
    requeues them at request_timeout, so one older than that is a serving pass
    that never ran - slot starvation (the 2700s HeavySlotTimeouts)."""
    reqs = open_verify(settings)
    if not reqs:
        return []
    from agentflow_loop import verify_lane_requests
    from agentflow_loop.verify_ledger import _age_s
    timeout_s = verify_lane_requests._request_timeout_s(settings)
    out = []
    for req in reqs:
        age = _age_s(req.get("requested_at"), now_utc)
        if age > timeout_s:
            out.append(f"verify: request {req.get('id')} open "
                       f"{int(age / 60)} min - past its {int(timeout_s / 60)} min "
                       "TTL, the lane never reached it")
    return out


def _flow_pass_s(settings) -> float:
    """One flow pass's worst-case minutes -> the queue-push debt unit."""
    try:
        return float(max(settings.pulse.flow_minutes)) * 60.0
    except (TypeError, ValueError, AttributeError):
        return 300.0


def _full_pass_s(settings) -> float:
    """One full pass's worst-case seconds - the unit a hook-slow repo's push debt is read in."""
    try:
        return float(max(settings.pulse.full_minutes)) * 60.0
    except (TypeError, ValueError, AttributeError):
        return 1800.0


def _hook_slow(repo) -> bool:
    """store.hook_slow, read-only; an unreadable store says not slow."""
    try:
        from directive_queue_mcp import store as queue_store
        return bool(queue_store.hook_slow(Path(repo)))
    except Exception:                                                    # noqa: BLE001
        return False


def _push_state(repo) -> str | None:
    """store.pending_defer_state, read-only: the dirt-watch tag a wedged
    pending repo carries this pass ("dirty"/"mid-rebase"/"diverged"/
    "unreachable"); an unreadable store says no tag."""
    try:
        from directive_queue_mcp import store as queue_store
        return queue_store.pending_defer_state(Path(repo))
    except Exception:                                                    # noqa: BLE001
        return None


def _queue_push_debt(settings, now: datetime, pending, git, hook_slow=None,
                     push_state=None) -> list[str]:
    """Pending-push repos whose oldest unpushed status commit predates N flow
    passes - the 15s-push-vs-170s-hook starvation: local commits landing, the
    remote never seeing them (the pending file alone cannot date the debt, so
    the repos' own @{u}..HEAD committer stamps are the signal). A hook-slow
    repo is deferred by the flow on purpose and pushed by the full level, so
    its debt line is 2 x full_minutes, not N flow passes. A repo the flush is
    deferring on state carries its tag on the line, so a wedged checkout is
    nameable at a glance (2026-11-17: a mid-rebase repo wedged queue push for
    hours with no surface naming why)."""
    hook_slow = hook_slow or _hook_slow
    push_state = push_state or _push_state
    flow_debt_s = QUEUE_PUSH_DEBT_PASSES * _flow_pass_s(settings)
    out = []
    for repo in pending():
        deferred = hook_slow(repo)
        debt_s = 2 * _full_pass_s(settings) if deferred else flow_debt_s
        code, text = git(repo, "log", "--format=%ct", "@{u}..HEAD")
        if code != 0 or not text.strip():
            continue            # no upstream on record - the age cannot be said
        stamps = [int(tok) for tok in text.split() if tok.isdigit()]
        if not stamps:
            continue
        age_min = int((now.timestamp() - min(stamps)) / 60)
        if now.timestamp() - min(stamps) > debt_s:
            state = push_state(repo)
            out.append(f"queue-push: {Path(repo).name} has {len(stamps)} "
                       f"unpushed status commit(s), oldest {age_min} min - "
                       + ("over 2 full passes (hook-slow, deferred to full)" if deferred
                          else f"over {QUEUE_PUSH_DEBT_PASSES} flow passes")
                       + (f"; deferred: {state}" if state else ""))
    return out


def _pulse_worktree_counts(settings) -> list[int]:
    """The stale_worktrees count per recorded `pulse {...}` summary, oldest
    first - the growth history pulse-seen.json itself does not keep."""
    counts = []
    try:
        path = Path(settings.log_file)
        size = path.stat().st_size
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            offset = max(0, size - _LOG_TAIL_BYTES)
            handle.seek(offset)
            if offset:
                handle.readline()        # drop the partial line a mid-file seek lands in
            lines = handle.read().splitlines()
    except OSError:
        return counts
    for line in lines:
        if " pulse {" not in line:
            continue
        try:
            summary = json.loads(line.split(" pulse ", 1)[1])
        except (ValueError, IndexError):
            continue
        wt = summary.get("stale_worktrees") if isinstance(summary, dict) else None
        counts.append(len(wt) if isinstance(wt, list) else 0)
    return counts


def _worktree_creep(settings, counts) -> list[str]:
    """stale_worktrees growing K pulse passes in a row - cleanup starvation:
    stale worktrees being created faster than the janitor sweep can retire
    them (the stale_worktrees scan was also one of the starvation culprits)."""
    window = list(counts)[-WORKTREE_CREEP_PASSES:]
    if len(window) < WORKTREE_CREEP_PASSES or window[-1] <= 0:
        return []
    if all(a < b for a, b in zip(window, window[1:])):
        return [f"worktrees: climbing "
                f"{' -> '.join(str(c) for c in window)} over {len(window)} "
                "passes - cleanup starved"]
    return []


def doctor_checks(settings, *, now=None, claude_ok=None, pending=None, git=None,
                  open_verify=None, worktree_counts=None,
                  hook_slow=None, push_state=None) -> list[tuple[bool, str]]:
    """The five stall detectors as (ok, line) rows for doctor.checks; only the
    findings (ok=False) reach the pulse's doctor: notification path."""
    now = now or datetime.now()
    now_utc = now if now.tzinfo else now.astimezone()
    claude_ok = claude_ok or _claude_ok
    if pending is None:
        def pending():
            try:
                from directive_queue_mcp import store as queue_store
                return queue_store.pending_repos()
            except Exception:                                            # noqa: BLE001
                return []
    git = git or _git
    open_verify = open_verify or _open_verify_requests

    findings: list[str] = []
    for probe in (
            lambda: _inbox_age(settings, now, claude_ok),
            lambda: _dispatch_skip(settings),
            lambda: _skipped_watch(settings),
            lambda: _maintenance_deferred(settings),
            lambda: _verify_wait(settings, now_utc, open_verify),
            lambda: _queue_push_debt(settings, now, pending, git, hook_slow,
                                     push_state),
            lambda: _worktree_creep(
                settings, worktree_counts if worktree_counts is not None
                else _pulse_worktree_counts(settings))):
        try:
            findings += probe()
        except Exception:                                                # noqa: BLE001
            pass            # a detector that cannot read its signal says nothing
    # [] on a clear pass, like hard_stop.doctor_checks: the absent finding IS
    # the clear signal, and a noise row would only renumber the fastpath ids.
    return [(False, f"stall: {line}") for line in findings]
