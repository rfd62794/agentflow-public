"""The verify lane: decide when a Review branch needs `agentflow verify` run
automatically, run it at most once at a time on this install, and cache the
Report keyed by head sha so a new push invalidates it (design point A of
docs/superpowers/specs/2026-09-27-auto-verify-merge.md - read that first).

It also serves the shared verify-request ledger (docs/VERIFY.md): JSONL on the
mailbox relay branch, claimed by compare-and-set push. The per-install holder
lock (try_lock below) still serializes actual suite runs - one verify per
install at a time, whichever source picked the work.

A conflict is its own outcome ("conflict"), never an empty tail: `verify()`'s
own Report already carries the real reason in `.reasons` even when the merge
failed before the suite ran (verify.py:359-370) - this module's job is only to
store that fact under a stable, inspectable name, not to reconstruct it.
"""

from __future__ import annotations

import inspect
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import (gate_log, harness_rows, heavy_gate, heavy_test_slot,
                            leases, main_red_verify, os_file_lock,
                            verify_adaptive, verify_lane_fit,
                            verify_lane_pr_scan, verify_lane_skip,
                            verify_lane_started, verify_lane_xdist,
                            verify_reports, verify_router,
                            verify_runner_probe, verify_smell)
from agentflow_loop.verify_ledger import (  # noqa: F401 - re-exported
    DEFAULT_MIN_RAM_GB, SCOPED_MIN_RAM_GB, REQUEST_KINDS, REQUESTS_PATH, Ledger,
    _age_s, _claimable, _fold, _now, open_requests, request, suite_footprint_gb,
    tier_floor_gb, footprint_need_gb)
from agentflow_loop.verify_reports import (  # noqa: F401 - re-exported
    DIR_NAME, _remote, _slug, report_path, save_report, stored_report)
# The request-serving block (the seam, RAM and delivery plumbing AND the
# _serve_request/_run_request claim->run->result lifecycle) lives in
# verify_lane_requests.py - split out when this file reached the size
# ratchet; re-exported so verify_lane.default_ledger/_seam/_free_ram/
# _watch_ram/_mailer/_deliver/_serve_request/_run_request/... keep working
# for callers and monkeypatching tests.
from agentflow_loop.verify_lane_requests import (  # noqa: F401 - re-exported
    REQUEST_TIMEOUT_S, RAM_SAMPLE_S, _accepts_requests, _config_env, _deliver,
    _free_ram, _mailer, _pr_commenter, _ram_floor, _request_need,
    _request_requeues, _request_timeout_s, _run_request, _seam, _serve_request,
    _verdict_text, _watch_ram, default_ledger, save_request_report)
# Candidate and the Review-row scan (candidates) live in verify_lane_candidates.py
# - split out when this file reached the size ratchet; re-exported so
# verify_lane.Candidate/candidates keep working for callers and tests.
from agentflow_loop.verify_lane_candidates import Candidate, candidates

LOCK_KIND = "verify_lane"
LOCK_KEY = "lock"
LOCK_NAME = "agentflow-verify-lane.lock"        # the lane's exclusion file under
                                                # <state_dir>/ - install-global, so a
                                                # manual `verify-lane` and the
                                                # tick-hosted lane (any checkout of this
                                                # install) can never run concurrently
# Deliberately longer than verify.DEFAULT_TIMEOUT_S (1800s) so an ordinary-length
# run never needs a mid-run renewal; a killed run's lock self-expires through
# leases.load()'s existing expiry check - no heartbeat thread, no new sweep.
LOCK_TTL_S = 2400

# The shared-ledger records and Ledger live in verify_ledger, the serving
# helpers (incl. REQUEST_TIMEOUT_S / RAM_SAMPLE_S) in verify_lane_requests
# (both re-exported above).

# holder -> the held QueueLock. The .git-common-dir file is the real exclusion
# (cross-worktree, like the queue's own lock); the leases claim under state_dir
# stays as the visibility record swarm_status reads.
_LOCKS: dict = {}


class _LaneLock:
    """The install-global lane exclusion: an OS file lock on
    <state_dir>/<LOCK_NAME> (os_file_lock), shared by EVERY entry point that
    runs a suite for this install - the tick-hosted lane and a manual
    `agentflow verify-lane` alike, whatever checkout the code runs from.

    The fd stays open for the whole hold and the file is never unlinked: the OS
    frees the lock when the process dies, so there is no stale lock to detect
    and nothing to steal. A live hold has NO max-hold cap - the started
    marker's own limit is the lane's wedge bound. Who holds it is a separate
    informational file (<name>.info: pid, verb), written after the acquire and
    never used for a decision."""

    def __init__(self, state_dir: Path, name: str | None = None,
                 info: dict | None = None):
        # `name`/`info` let another exclusion reuse this primitive:
        # heavy_test_slot's per-machine suite slot is the same lock under a
        # different name, with its verb in the info file. LOCK_NAME is read
        # HERE, not as a default argument: tests give each worker its own
        # lane-lock name by monkeypatching the module global.
        self._path = Path(state_dir) / (name or LOCK_NAME)
        self._info = dict(info or {})
        self._fd: int | None = None

    @property
    def _held(self) -> bool:
        return self._fd is not None

    def try_acquire(self) -> bool:
        if self._fd is not None:
            return True
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(self._path), os.O_RDWR | os.O_CREAT, 0o600)
        except OSError:
            return False
        if not os_file_lock.try_lock(fd):
            os.close(fd)
            return False
        self._fd = fd
        try:                                    # informational only
            os_file_lock.info_path(self._path).write_text(json.dumps(
                {"pid": os.getpid(), "at": time.time(), **self._info}),
                encoding="utf-8")
        except Exception:                                        # noqa: BLE001
            pass
        return True

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:                    # while still holding: no later holder's info is hit
            os_file_lock.info_path(self._path).unlink()
        except OSError:
            pass
        os_file_lock.unlock(fd)
        os.close(fd)


def try_lock(state_dir: Path, holder: str, ttl_s: int = LOCK_TTL_S) -> bool:
    """True and held, or False - another live holder already has it. The exclusion
    is _LaneLock's file under this install's state_dir (one attempt, a dead
    holder's pid is stolen); the leases claim stays as the advisory,
    same-install visibility record peers read."""
    lock = _LaneLock(state_dir)
    if not lock.try_acquire():
        return False
    try:
        with leases.locked(state_dir) as claims:
            key = f"{LOCK_KIND}:{LOCK_KEY}"
            now = time.time()
            current = claims.get(key)
            if current and current.get("holder") != holder and current.get("expires_at", 0) > now:
                return False
            claims[key] = {"kind": LOCK_KIND, "key": LOCK_KEY, "holder": holder,
                           "ttl_s": ttl_s, "claimed_at": now, "expires_at": now + ttl_s}
            if not leases.save(state_dir, claims):
                return False
            _LOCKS[holder] = lock
            return True
    finally:
        # Any path that did not register the lock must not leak the file: a live
        # pid in a dropped lock is unwedgeable until this process exits.
        if _LOCKS.get(holder) is not lock:
            lock.release()


def release_lock(state_dir: Path, holder: str) -> None:
    with leases.locked(state_dir) as claims:
        key = f"{LOCK_KIND}:{LOCK_KEY}"
        if claims.get(key, {}).get("holder") == holder:
            claims.pop(key, None)
            leases.save(state_dir, claims)
    lock = _LOCKS.pop(holder, None)
    if lock is not None:
        lock.release()


def _outcome(rep) -> str:
    return verify_reports.outcome_of(rep)


def _reported(state_dir, c: Candidate) -> bool:
    """A stored report stands - except a retry-due verify-error or a `died`
    one, and except an `inconclusive` (P2): a suite kill is infrastructure,
    not a verdict, so the row must not settle on it - the backoff ledger
    parks the sha instead."""
    rep = stored_report(state_dir, c.repo, c.branch, c.sha)
    if rep is None:
        return False
    if rep.get("outcome") in ("died", "inconclusive"):
        return False
    return not verify_runner_probe.retry_due(rep)


from agentflow_loop.verify_lane_payload import _payload  # noqa: E402,F401 - re-exported


def default_seams() -> SimpleNamespace:
    from agentflow_loop import verify as verify_mod
    return SimpleNamespace(scan=None, git=verify_mod._git,
                           verify=lambda repo_root, branch, base, suite=None,
                           tier="full", expected_sha=None, force_full=False:
                           verify_mod.verify(
                               repo_root, branch, base=base, suite=suite,
                               tier=tier, baseline=True,
                               expected_sha=expected_sha, force_full=force_full,
                               remote=_remote(repo_root,
                                              Path(repo_root).resolve().name)))
    # scan is filled in by run_one from directive_queue_mcp.scanner - kept as a
    # separate seam field so tests can fake it without importing that package.


# ---- tiered verification (verify_tier.py: the pure gate) ------------------------------------


def _classify(seams, repo_root, repo: str, base_ref: str, head_ref: str,
              declared=None, docs_globs=None, settings=None):
    """(tier, suite, files) for this diff - verify_tier.classify over the
    lane's git seam (kept lazy: verify_tier pulls in merge_ready). `declared`
    is the row/request's change class - the combined verdict's other side."""
    from agentflow_loop import verify_tier
    return verify_tier.classify(seams.git, repo_root, repo, base_ref, head_ref,
                                _remote(repo_root, repo), declared=declared,
                                docs_globs=docs_globs, settings=settings)


def _resolve_tier(requested: str, eligible: str) -> str:
    """verify_tier.resolve_tier - the requested ceiling vs the gate's answer."""
    from agentflow_loop import verify_tier
    return verify_tier.resolve_tier(requested, eligible)


def _takes_force_full(fn) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return "force_full" in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def _run_verify(seams, repo_root, branch, base, suite, tier, expected_sha=None,
                force_full=False):
    """seams.verify(repo_root, branch, base[, suite, tier], expected_sha=) -
    expected_sha is the row's/request's pinned head: verify() refuses when the
    resolved remote tip is not it (rep.head_mismatch -> "stale_ref").
    `force_full` (a force-full request) is passed only when set and only to a
    seam that takes it (default_seams does), so it reaches verify() and blocks
    every new reuse there."""
    if force_full and _takes_force_full(seams.verify):
        return seams.verify(repo_root, branch, base, suite, tier,
                            expected_sha=expected_sha, force_full=True)
    if tier == "full" and suite is None:
        return seams.verify(repo_root, branch, base, expected_sha=expected_sha)
    return seams.verify(repo_root, branch, base, suite, tier,
                        expected_sha=expected_sha)


def _scan_floor(seams, settings, repo: str, tier: str) -> float:
    """The free GB a scan candidate's suite needs: the ledger's last measured
    footprint for (repo, tier) when one resolves, else the tier's floor - the
    same fit check _serve_request applies to requests."""
    ledger = getattr(seams, "ledger", None)
    if ledger is None and settings is not None:
        try:
            ledger = default_ledger(settings)
        except Exception:                                        # noqa: BLE001
            ledger = None
    if ledger is not None:
        try:
            measured = suite_footprint_gb(ledger.read(), repo, tier,
                                          install=getattr(settings, "name", None))
        except Exception:                                        # noqa: BLE001
            measured = None
        return footprint_need_gb(measured, tier)
    return footprint_need_gb(None, tier)


def _lane_log(seams, settings, line: str) -> None:
    """One beat line for lane events (e.g. `scan-deferred: ram`): the `log`
    seam in tests, else this install's tick log. Logging never fails a pass."""
    try:
        sink = getattr(seams, "log", None)
        if sink is not None:
            sink(line)
            return
        path = getattr(settings, "log_file", None)
        if path:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} verify-lane: {line}\n")
    except Exception:                                            # noqa: BLE001
        pass


# The shared request ledger (_run_request/_serve_request and their need,
# requeue and accept helpers) lives in verify_lane_requests.py - split out
# when this file reached the size ratchet; re-exported above.


def run_one(workspace_root: Path, state_dir: Path, holder: str, *, seams=None,
            settings=None) -> dict | None:
    """One pass: on an `[verify] accept_requests` install, claim and run the
    oldest fitting verify request first; then verify at most one Review
    candidate whose head sha has no cached report. None means nothing ran -
    nothing needed it, or another holder has the lock (both normal)."""
    if seams is None:
        from directive_queue_mcp import scanner
        seams = default_seams()
        seams.scan = lambda root: scanner.scan_workspace(Path(root))
    verify_lane_started.sweep_overdue(state_dir, seams, settings)
    # [verify.cloud.gcp] auto_start: start the stopped verify VM for queued
    # cloud_ok requests - every pass, before the lock (a running gate must not
    # hide the queue), independent of accept_requests; throttled, never raises
    # (docs/runbooks/verify-vm-on-demand.md).
    from agentflow_loop import verify_vm_queue
    verify_vm_queue.lane_hook(settings, state_dir, seams,
                              log=lambda line: _lane_log(seams, settings, line))
    if not try_lock(state_dir, holder):
        # default-off second slot: one light request beside the heavy suite
        from agentflow_loop import verify_light_slot
        return verify_light_slot.serve_beside(
            workspace_root, state_dir, holder, seams=seams, settings=settings)
    leases_taken = []                      # exact heavy leases this pass admitted
    try:
        if _accepts_requests(settings):
            # Requests before the scan: the PR auto-scan can cost many
            # minutes on a wide repo set, and a queued request (urgent ones
            # especially) must not starve behind it. Scan only when no
            # request ran this pass, then serve once more ONLY when the scan
            # filed new requests - the old scan-then-serve same-pass behavior
            # - so an idle pass never pays the serve walk (and its skip
            # logging) twice.
            got = _serve_request(Path(workspace_root), holder, settings, seams,
                                 state_dir=state_dir)
            if got is not None:
                return got
            filed = verify_lane_pr_scan.scan(workspace_root, state_dir,
                                             settings, seams)
            if filed:
                got = _serve_request(Path(workspace_root), holder, settings,
                                     seams, state_dir=state_dir)
                if got is not None:
                    return got
        free = _seam(seams, "free_ram", _free_ram)
        try:
            from agentflow_loop import free_ramp
            found = free_ramp.claim_order(
                settings, candidates(workspace_root, seams, settings),
                lambda c: c.sha)
        except Exception:                        # noqa: BLE001
            found = candidates(workspace_root, seams, settings)
        # External projects first (harness_rows): a stable re-sort keeping the
        # claim order within each rank.
        found = harness_rows.order(found, settings, repo_of=lambda c: c.repo,
                                   priority_of=lambda c: c.priority)
        already = sum(1 for c in found if _reported(state_dir, c))
        prepared = {}
        hold = {"skipped": {"merged": 0, "timeout": 0, "stale": 0,
                            "harness": 0, "resource_kill": 0, "capacity": 0}}
        people = harness_rows.people()
        # [verify.adaptive]: the park window and the capacity gate read the
        # install's config once per pass; disabled is byte-identical.
        adaptive_cfg = verify_adaptive.config_for(settings)
        adaptive_on = verify_adaptive.enabled(adaptive_cfg)
        park_window_s = adaptive_cfg["inconclusive_backoff_s"] \
            if adaptive_on else verify_lane_skip.BACKOFF_S

        def _skipped_note() -> str:
            return verify_lane_skip.skipped_note(hold["skipped"])

        def _scannable():
            # Lazily the candidates still needing a run: a standing report, a
            # merged head, a backoff-parked timeout/stale head, or a deleted
            # remote branch (its verdict parks in `hold`) each skip the sha.
            for c in found:
                # A harness row waits unless a blocker or person-approved;
                # a row with no queue log at all keeps the old path.
                if getattr(c, "queue_log", None) and \
                        not harness_rows.auto_work_allowed(settings, c, people):
                    hold["skipped"]["harness"] += 1
                    gate_log.note(state_dir, f"harness-held: {c.repo}/{c.branch}",
                                  "not a blocker and not approved by a person",
                                  lambda line: _lane_log(seams, settings, line))
                    continue
                gate_log.clear(state_dir, f"harness-held: {c.repo}/{c.branch}")
                if _reported(state_dir, c):
                    _lane_log(seams, settings,
                              f"skip {c.repo}/{c.branch} @ {c.sha[:7]}: "
                              "stored report")
                    continue
                st = verify_lane_started.started_outcome(
                    state_dir, c, time.time(), getattr(seams, "pid_alive", None),
                    log=lambda line: _lane_log(seams, settings, line),
                    settings=settings, seams=seams,
                    tick_kill_max=verify_lane_started.tick_kill_max(settings))
                if st is not None:
                    continue                 # a died record just settled, or still running
                repo_root = Path(workspace_root) / c.repo
                remote = _remote(repo_root, c.repo)
                payload = verify_reports.deleted_branch(seams, repo_root, state_dir, c)
                if payload is not None:
                    _lane_log(seams, settings,
                              f"skip {c.repo}/{c.branch} @ {c.sha[:7]}: "
                              "branch deleted on remote")
                    hold["payload"] = payload
                    return
                if verify_lane_skip.already_merged(seams, repo_root, c, remote):
                    _lane_log(seams, settings,
                              f"skip {c.repo}/{c.branch} @ {c.sha[:7]}: "
                              "already merged")
                    hold["skipped"]["merged"] += 1
                    continue
                left = verify_lane_skip.backoff_left(
                    state_dir, c.repo, c.branch, c.sha, time.time(),
                    window_s=park_window_s)
                if left > 0:
                    why = verify_lane_skip.park_reason(
                        state_dir, c.repo, c.branch, c.sha)
                    _lane_log(seams, settings,
                              f"skip {c.repo}/{c.branch} @ {c.sha[:7]}: "
                              f"backoff after {why} ({left / 3600:.1f}h left)")
                    hold["skipped"]["timeout"] += 1
                    continue
                rk = verify_lane_skip.resource_kill_backoff_left(
                    state_dir, c.repo, c.branch, c.sha, time.time())
                if rk > 0:
                    _lane_log(seams, settings, f"skip {c.repo}/{c.branch} @ "
                              f"{c.sha[:7]}: backoff after resource-kill "
                              f"({rk / 3600:.1f}h left)")
                    hold["skipped"]["resource_kill"] += 1
                    continue
                stale = verify_lane_skip.stale_backoff_left(
                    state_dir, c.repo, c.branch, c.sha, time.time())
                if stale > 0:
                    resolved = (verify_lane_skip.stale_head(
                        state_dir, c.repo, c.branch, c.sha)
                        or {}).get("resolved_sha") or ""
                    _lane_log(seams, settings,
                              f"skip {c.repo}/{c.branch} @ {c.sha[:7]}: "
                              f"stale head (resolved "
                              f"{str(resolved)[:7] or 'unknown'}), "
                              f"backoff {stale / 3600:.1f}h left")
                    hold["skipped"]["stale"] += 1
                    continue
                yield c
        def _need(c):
            # (need_gb, tier) for the fit walk; scan work has no request record,
            # so the tier comes from the diff itself (plus the row's declared
            # change class) and the run context is stashed for the winner -
            # classify never runs twice on it.
            repo_root = Path(workspace_root) / c.repo
            remote = _remote(repo_root, c.repo)
            tier, cmd, files = _classify(seams, repo_root, c.repo,
                                         f"{remote}/{c.base_branch}",
                                         f"{remote}/{c.branch}",
                                         declared=c.change_class,
                                         docs_globs=verify_router.docs_globs(settings),
                                         settings=settings)
            prepared[c] = repo_root, tier, cmd, files
            return _scan_floor(seams, settings, c.repo, tier), tier
        pick = verify_lane_fit.next_fitting(
            _scannable(), need_for=_need,
            free=float(free()), floor=_ram_floor(settings),
            log=lambda line: _lane_log(seams, settings, line))
        if pick is None:                        # none fit, or a deleted branch answered
            _lane_log(seams, settings, "pass: nothing to verify" + _skipped_note())
            verify_lane_xdist.offer_pending(workspace_root, state_dir, holder, settings, seams,
                                            lambda line: _lane_log(seams, settings, line))
            return hold.get("payload")
        repo_root, tier, cmd, files = prepared[pick]
        if adaptive_on and tier == "full":
            # P3's capacity gate: when the ledger's projection for this
            # (repo, full) cannot fit under the cap it would get - loaded
            # box, expected share too small - starting the run is a run it
            # must lose. Leave the head for a faster installation and say
            # why; a missing projection never refuses (fits on doubt).
            check = verify_adaptive.capacity_gate(
                settings, state_dir, pick.repo, tier, adaptive_cfg)
            if check is not None and not check["fits"]:
                proj = check.get("projected_s") or 0
                share = check.get("expected_share")
                share_txt = f" at expected share {share:.0f}%" \
                    if share is not None else ""
                _lane_log(
                    seams, settings,
                    f"skip {pick.repo}/{pick.branch} @ {pick.sha[:7]}: "
                    f"capacity - projected {proj:.0f}s over cap "
                    f"{check['cap_s']:.0f}s{share_txt}; left for a faster "
                    "installation")
                hold["skipped"]["capacity"] += 1
                return hold.get("payload")
        dec = heavy_gate.admit(
            settings, kind="verify", holder=holder, free_ram=free,
            log=lambda line: _lane_log(seams, settings, line),
            pid_alive=getattr(seams, "pid_alive", None))
        if not dec.ok:
            # Held, not failed: no report, no marker, no timeout backoff.
            return hold.get("payload")
        leases_taken.append(dec.lease)
        _lane_log(seams, settings,
                  f"candidate {pick.repo}/{pick.branch} @ {pick.sha[:7]}: "
                  f"verifying (tier {tier})")
        # The heavy slot is taken BEFORE the started marker is written: the
        # marker's limit_s is the suite's own ceiling, so a slot wait (up to
        # 2700 s) inside it would count against the overdue watchdog. _verify's
        # own slot wrap is re-entrant per thread, so it takes no second one.
        try:
            with heavy_test_slot.slot("verify-lane", settings=settings,
                                      state_dir=state_dir,
                                      hold_limit_s=verify_lane_started.run_limit_s(
                                          repo_root, settings, tier),
                                      log=lambda line: _lane_log(seams, settings, line)):
                marker = verify_lane_started.begin(
                    seams, settings, state_dir, repo_root, pick.repo, pick.branch,
                    pick.sha, tier=tier)
                base, on_head = main_red_verify.base_for(
                    state_dir, pick, settings, seams)
                rep = verify_lane_started.run_guarded(lambda: _run_verify(
                    seams, repo_root, pick.branch, base, cmd, tier,
                    expected_sha=pick.sha), pick.branch, pick.sha)
                rep = main_red_verify.marked(rep, on_head)
        except heavy_test_slot.HeavySlotTimeout as exc:
            # Held, not failed: no report, no marker, no timeout backoff - the
            # next pass tries again.
            _lane_log(seams, settings,
                      f"skip {pick.repo}/{pick.branch} @ {pick.sha[:7]}: {exc}")
            return hold.get("payload")
        # A governor kill is a non-verdict (machine pressure): its own 1h
        # park, no stored report, never merge-blocking.
        if getattr(rep, "resource_kill", False):
            verify_lane_skip.record_resource_kill(
                state_dir, pick.repo, pick.branch, pick.sha, time.time())
            _lane_log(seams, settings, f"resource-kill: {pick.repo}/"
                      f"{pick.branch} @ {pick.sha[:7]}: "
                      f"{rep.resource_kill_reason or 'governor'}")
            verify_lane_started.remove_started(marker, reset_kills=True)
            return hold.get("payload")
        # A killed run's `inconclusive` record is infrastructure, never a
        # verdict on the diff: the row must not settle on it (_reported
        # looks past it), and without the ledger entry the same sha is
        # re-picked every pass and burns the limit again. The park carries
        # which stop and which tier; any other outcome clears the key. The
        # signal is the runner's kill marker in rep.tail.
        if verify_lane_skip.killed(rep):
            verify_lane_skip.record_timeout(
                state_dir, pick.repo, pick.branch, pick.sha, time.time(),
                reason=verify_lane_skip.kill_reason(rep), tier=tier)
        else:
            verify_lane_skip.clear_timeout(state_dir, pick.repo, pick.branch,
                                           pick.sha)
        if getattr(rep, "head_mismatch", False):
            # the row's head and the resolved tip disagree: no report -
            # stale evidence is worse than none. The recorded sha parks for
            # a day so the next pass skips it instead of re-picking it.
            verify_lane_skip.record_stale_head(
                state_dir, pick.repo, pick.branch, pick.sha,
                getattr(rep, "head", "") or None, time.time())
            _lane_log(seams, settings, f"stale_ref: {pick.repo}/{pick.branch} - "
                      f"{(rep.reasons or ['resolved head moved'])[0]}")
            verify_lane_started.remove_started(marker, reset_kills=True)
            return hold.get("payload")
        payload = _payload(pick, rep, tier=tier, files_checked=len(files),
                           declared_class=pick.change_class)
        _lane_log(seams, settings,
                  f"candidate {pick.repo}/{pick.branch} @ {pick.sha[:7]}: "
                  f"{payload['outcome']}")
        save_report(state_dir, pick.repo, pick.branch, pick.sha, payload)
        verify_lane_xdist.note_total(state_dir, pick.repo, rep, tier)
        verify_lane_started.remove_started(marker, reset_kills=True)
        _lane_log(seams, settings,
                  f"pass: {len(found)} candidate(s) seen, {already} already "
                  f"reported, verified 1{_skipped_note()}; the rest wait for "
                  "the next pass (one run per pass by design)")
        return payload
    finally:
        for taken in leases_taken:
            heavy_gate.release(settings, taken)
        release_lock(state_dir, holder)


from agentflow_loop.verify_lane_cli import cloud_main, main, request_main  # noqa: E402,F401
