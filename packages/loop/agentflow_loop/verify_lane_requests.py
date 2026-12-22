"""Request-serving for the verify lane's shared ledger (docs/VERIFY.md): the
config/env plumbing, the RAM floor arithmetic, the trough sampler, the
verdict-delivery (mail + optional PR comment) - and _serve_request /
_run_request themselves, the claim->run->result lifecycle they serve.

Split out of verify_lane.py (2026-10-11; the serving functions followed on
a later pass) to keep that module under the architecture size ratchet
(docs/architecture/violations-baseline.txt's 600-line guard) - pure moves,
no behaviour change. verify_lane re-imports every name so
verify_lane.default_ledger/_seam/_free_ram/_watch_ram/_mailer/_deliver/
_serve_request/_run_request/... keep working for callers and monkeypatching
tests; the serving functions reach verify_lane's own names through the
module object so a patch lands exactly where it always did (the
verify_lane_cli.py convention).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from agentflow_loop import (harness_rows, heavy_gate, mailbox_relay,
                            secret_redact, verify_cache, verify_cloud_audit,
                            verify_cloud_evidence, verify_cloud_lane,
                            verify_cloud_provenance, verify_fast_lane,
                            verify_lane_fit, verify_lane_payload,
                            verify_lane_read, verify_lane_started,
                            verify_result_sig, verify_router, verify_router_ops,
                            verify_smell)
from agentflow_loop.verify_lane_expiry import expire_stale as _expire_stale
from agentflow_loop.verify_ledger import (Ledger, _age_s, _fold, _now,
                                          footprint_need_gb, open_requests,
                                          suite_footprint_gb)
from agentflow_loop.verify_lane_requests_cloud import (  # noqa: F401
    _accepts_requests, _mailer, _pr_commenter, _request_requeues,
    _request_timeout_s, _verdict_text, save_request_report)
from agentflow_loop.verify_reports import _remote

REQUEST_TIMEOUT_S = 2 * 3600                  # [verify] request_timeout default
RAM_SAMPLE_S = 10.0                           # the trough sampler's period

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def _config_env(settings) -> dict | None:
    """{"AGENTFLOW_CONFIG": settings.source} for a loaded settings; {} when it
    carries none (a test namespace never reads the real install's config); None
    with no settings at all (the CLI's `verify request`, where env rules)."""
    if settings is None:
        return None
    src = getattr(settings, "source", None)
    return {"AGENTFLOW_CONFIG": str(src)} if src else {}


def default_ledger(settings=None) -> Ledger | None:
    """The ledger on this install's [mailbox] relay; None when none resolves."""
    from directive_queue_mcp import mailbox_client
    env = _config_env(settings)
    block = mailbox_client.config_block(env)
    branch = mailbox_relay.open_relay(block, env=env)
    return Ledger(branch) if branch is not None else None


def _ram_floor(settings) -> float:
    """This install's mode-adjusted `[limits] min_free_ram_gb` (gaming lifts
    it) - the base of the suite-fit headroom (free - this >= a suite's need).
    NOT heavy_gate.ram_floor: the 4.0 GB heavy START check is separate, and
    stacking the two would demand a suite's need on top of 4 GB. Kept under
    this name because verify_lane re-exports it and tests patch it."""
    from agentflow_loop import heavy_gate
    return heavy_gate.mode_floor(settings)


def _seam(seams, name, default):
    got = getattr(seams, name, None)
    return got if got is not None else default


def _free_ram() -> float:
    from agentflow_loop import resources
    return float(resources.free_ram_gb())


def _watch_ram(free, stop: threading.Event, samples: list) -> None:
    """Sample free RAM while a suite runs - the trough is its real footprint."""
    while not stop.is_set():
        try:
            samples.append(float(free()))
        except Exception:                                            # noqa: BLE001
            pass
        stop.wait(RAM_SAMPLE_S)


def _deliver(seams, settings, repo_root: Path, req: dict, result: dict) -> None:
    """Verdict mail to the requester + optional PR comment. A failed delivery
    lands in the record ("mailed"/"commented"), never raises."""
    try:
        _seam(seams, "mail", _mailer(_config_env(settings)))(
            req.get("requester") or "", "verdict", _verdict_text(req, result))
        result["mailed"] = True
    except Exception as exc:                                        # noqa: BLE001
        result["mailed"] = f"failed: {exc}"
    if req.get("pr"):
        try:
            _seam(seams, "pr_comment", _pr_commenter(repo_root))(
                int(req["pr"]), result.get("tail") or _verdict_text(req, result))
            result["commented"] = True
        except Exception as exc:                                    # noqa: BLE001
            result["commented"] = f"failed: {exc}"


def _run_request(workspace_root: Path, holder: str, settings, seams, ledger,
                 req: dict, state_dir=None) -> dict:
    """One claimed request: verify() pinned to req["sha"], then the result record
    and the verdict mail. A branch that moved is recorded "moved", never run."""
    from agentflow_loop import verify as verify_mod, verify_lane
    repo_root = Path(workspace_root) / req["repo"]
    sha, branch = req["sha"], req["branch"]
    base = req.get("base") or "main"
    free = _seam(seams, "free_ram", _free_ram)
    remote = _remote(repo_root, req["repo"])
    code, _ = seams.git(repo_root, "fetch", "-q", remote)
    actual = ""
    if code == 0:
        code, out = seams.git(repo_root, "rev-parse", "--verify", "-q",
                              f"{remote}/{branch}")
        actual = out.strip().splitlines()[0] if code == 0 and out.strip() else ""
    # The requested tier (a tier name or a change class) is a floor: the lane
    # re-derives the diff's eligibility itself and runs it only when it meets
    # that floor - the declared class goes into classify so its floor is
    # applied there too. A repo in [verify.router] mode "auto" then re-derives
    # per the request's tier_mode (verify_router_ops.authority).
    declared = str(req.get("tier") or "full")
    globs = verify_router.docs_globs(settings)
    eligible, cmd, files = verify_lane._classify(
        seams, repo_root, req["repo"], f"{remote}/{base}", sha,
        declared=declared, docs_globs=globs, settings=settings)
    tier = verify_lane._resolve_tier(declared, eligible)
    tier, cmd, files = verify_router_ops.authority(
        settings, req, (tier, cmd, files, eligible),
        lambda d: verify_lane._classify(seams, repo_root, req["repo"],
                                        f"{remote}/{base}", sha, declared=d,
                                        docs_globs=globs, settings=settings))
    # The pin is a prefix: an abbreviated request sha matches the full
    # resolved tip (vr-01m5511245 died to a bare `actual != sha` compare) -
    # but only at git's own 7-char abbreviation floor: a shorter pin would
    # prefix-match (almost) any head and run unpinned. request() refuses
    # them at write time; a hand-edited or foreign record still fails closed.
    if len(sha) < 7 or not actual.startswith(sha):
        why = f"{remote}/{branch} is {actual[:12] or 'gone'}, not the pinned {sha[:12]}"
        result = {"type": "result", "id": req["id"], "install": holder,
                  "repo": req["repo"], "branch": branch, "sha": sha,
                  "requested_sha": sha, "outcome": "moved", "safe": False,
                  "counts": {}, "smell": "none",
                  "reasons": [why], "duration_s": 0.0, "tail": "",
                  "tier": tier, "files_checked": len(files),
                  "declared_class": declared, "effective_tier": tier,
                  "at": _now()}
        verify_lane._lane_log(seams, settings,
                              verify_lane_payload._request_result_line(result))
        _deliver(seams, settings, repo_root, req, result)
        ledger.append(result, f"verify: {req['id']} moved")
        return result
    # The slot comes before the marker, watcher and clock (verify_lane_slotted);
    # the junit provenance file (cloud peers, full tier) wraps the whole run.
    from agentflow_loop import verify_lane_slotted
    cmd, junit_path, junit_cleanup = verify_cloud_provenance.prepare_junit(
        seams, settings, repo_root, tier, cmd)
    stop, samples, watcher = threading.Event(), [float(free())], None
    try:
        try:
            rep, marker, t0, watcher = verify_lane_slotted.run_slotted(
                seams, settings,
                state_dir if state_dir is not None else getattr(settings, "state_dir", None),
                repo_root, req, branch=branch, sha=sha, base=base, cmd=cmd, tier=tier,
                free=free, stop=stop, samples=samples, watch=_watch_ram,
                heavy=not verify_fast_lane.is_fast_tier(tier, settings, req["repo"]))
        finally:
            stop.set()
            if watcher is not None:
                watcher.join(timeout=5)
            try:
                samples.append(float(free()))
            except Exception:                                        # noqa: BLE001
                pass
        prov = verify_cloud_evidence.provenance(
            seams, settings, repo_root, rep, junit_path=junit_path)
    finally:
        junit_cleanup()
    free0 = samples[0]                  # the free RAM when the slot was held
    result = {"type": "result", "id": req["id"], "install": holder,
              "repo": req["repo"], "branch": branch,
              "sha": rep.head or sha, "requested_sha": sha,
              "outcome": verify_lane._outcome(rep) if rep.head == "" or rep.head.startswith(sha)
              else "moved",
              "safe": bool(rep.safe), "counts": dict(rep.counts),
              "failures": list(getattr(rep, "failures", []))[:20],
              "new_failures": list(rep.new_failures)[:20],
              "reasons": list(rep.reasons), "line": rep.line,
              "duration_s": round(time.monotonic() - t0, 1),
              "tail": secret_redact.redact_text(
                  _seam(seams, "render", verify_mod.render)(rep)),
              "used_ram_gb": max(0.0, round(free0 - min(samples), 1)),
              **verify_fast_lane.cold_fields(rep, time.monotonic() - t0),
              "tier": tier, "files_checked": len(files),
              "declared_class": declared, "effective_tier": tier,
              **({"skip_reason": rep.skip_reason}
                 if getattr(rep, "skip_reason", "") else {}),
              # additive: the killed run's starved|hung|none annotation
              "smell": verify_smell.of(rep),
              # additive (P2): which early stop an inconclusive result names
              # and the projection it carried - same fields the stored
              # report payload carries
              **({"kill_reason": rep.kill_reason}
                 if getattr(rep, "kill_reason", "") else {}),
              **({"projected_total_s": rep.projected_total_s}
                 if getattr(rep, "projected_total_s", None) else {}),
              # additive: the result-cache key fields (verify_cache.ingest)
              **verify_cache.result_fields(rep), **prov, "at": _now()}
    verify_smell.stamp_tail(result)
    verify_lane._lane_log(seams, settings,
                          verify_lane_payload._request_result_line(result))
    # Same stored report a lane candidate leaves; fail-soft, base-gated inside
    # (safe runs on the repo's canonical merge base only - a.6's evidence
    # write, with save_run's guards so a non-green or wrong-base run can
    # never mint the merge evidence a scan pass would). rep.base is what the
    # run verified onto: a real verify() always stamps it; a bare fake only
    # knows the request's base.
    rep.base = rep.base or base
    save_request_report(state_dir if state_dir is not None
                        else getattr(settings, "state_dir", None),
                        req["repo"], branch, rep, repo_root,
                        tier=tier, files_checked=len(files),
                        declared_class=declared)
    _deliver(seams, settings, repo_root, req, result)
    signed = verify_result_sig.sign(result, settings)
    ledger.append(signed, f"verify: result for {req['id']} ({result['outcome']})")
    verify_cloud_audit.compare_after_append(
        settings, ledger, signed, mail=getattr(seams, "mail", None))
    if result["outcome"] in ("queue-timeout", "resource-kill") \
            and not req.get("queue_timeout_requeue"):
        # A queue wait or governor kill (non-verdicts): one urgent front-of-line
        # requeue, original clock kept; a second one then lands for good.
        try:
            from agentflow_loop import verify_lane_expiry
            new = verify_lane_expiry.front_requeue(req)
            ledger.append(new, f"verify: {req['id']} {result['outcome']} - "
                               f"requeued at front as {new['id']}")
            verify_lane._lane_log(
                seams, settings,
                f"request {req['id']} {result['outcome']} - requeued at front "
                f"as {new['id']} (urgent)")
        except Exception as exc:                             # noqa: BLE001
            verify_lane._lane_log(seams, settings,
                                  f"request {req['id']} {result['outcome']} "
                                  f"requeue failed: {exc}")
    # (c): a starved timeout earns ONE budgeted urgent requeue (see verify_smell)
    verify_smell.maybe_requeue(
        ledger, req, result, settings,
        log=lambda line: verify_lane._lane_log(seams, settings, line))
    verify_lane_started.remove_started(marker, reset_kills=True)
    return result


def _serve_request(workspace_root: Path, holder: str, settings, seams,
                   state_dir=None) -> dict | None:
    """One request pass: expire requests past request_timeout (requeueing
    once by default, then mailing `unclaimed`), re-serve this install's own
    open claims first, then claim and run the oldest open request whose need
    fits free RAM and the install floor. None when nothing fit or the ledger
    is out."""
    from agentflow_loop import verify_lane, verify_lane_expiry
    ledger = getattr(seams, "ledger", None) or verify_lane.default_ledger(settings)
    if ledger is None:
        return None
    records = verify_lane_read.read_records(settings, ledger, seams)  # bounded peer ingest
    if records is None:                          # logged; the Review scan runs below
        return None
    now = _seam(seams, "now", lambda: datetime.now(timezone.utc))()
    timeout_s = _request_timeout_s(settings)
    ttl_s = verify_lane_expiry.request_ttl_s(settings)
    requeues = _request_requeues(settings)
    open_now = open_requests(records)
    from agentflow_loop import verify_lane_pr_scan
    allowed = verify_lane_pr_scan.allowed_repos(settings)
    if allowed is not None:
        # `[verify_lane] repos` is this install's allow-list: a request for a
        # repo outside it is skipped - left pending for an install that allows
        # it. Requests are install-agnostic records: the skip must happen
        # BEFORE the expiry walk so a disallowed request is never consumed,
        # requeued or failed here either.
        kept = [r for r in open_now if str(r.get("repo") or "") in allowed]
        if len(kept) != len(open_now):
            out = [r for r in open_now if r not in kept]
            verify_lane._lane_log(
                seams, settings,
                f"skipped {len(out)} open request(s): repo outside "
                "[verify_lane] repos - left pending for an install that "
                "allows it: " + ", ".join(
                    f"{r.get('id')}({r.get('repo')})" for r in out[:10]))
        open_now = kept
    # [verify.cloud] serve: a linux install that opted in as a cloud peer
    # serves ONLY tier=full, cloud_ok, allowlisted, unprotected requests -
    # everything else stays open for a Windows install, skipped BEFORE the
    # expiry walk so an ineligible request is never consumed, requeued or
    # failed here either (Verify_Cloud_Lane directive, P1). With `serve`
    # absent or false this block is skipped entirely - a Tower with
    # `accept = true` and `serve` unset serves requests exactly as before,
    # cloud_ok ones included. `serve = true` on a non-linux box is a
    # misconfiguration: one log line, and requests are served normally.
    if verify_cloud_lane.serve_enabled(settings):
        platform = str(_seam(seams, "platform", sys.platform))
        if not platform.startswith("linux"):
            verify_lane._lane_log(
                seams, settings,
                "[verify.cloud] serve=true on a non-linux install - cloud "
                "serving refused; requests are served normally")
        else:
            stopped = verify_cloud_lane.stopped(ledger)
            kept, whys = [], []
            for req in open_now:
                ok, why = verify_cloud_lane.serves(
                    settings, req, platform=platform, stopped=stopped)
                if ok:
                    kept.append(req)
                else:
                    whys.append(why)
            if whys:
                verify_lane._lane_log(
                    seams, settings,
                    f"skipped {len(whys)} open request(s): {whys[0]} - left "
                    "pending for a Windows install")
            open_now = kept
    live = []
    for req in open_now:
        # request_ttl is the WHOLE-life ceiling, before the 2h wait bound: a
        # request past it is closed `expired` - never run, never requeued.
        if verify_lane_expiry.is_stale(req, now, ttl_s):
            _expire_stale(workspace_root, holder, settings, seams, ledger, req,
                          now, ttl_s)
            continue
        if _age_s(req.get("requested_at"), now) <= timeout_s:
            live.append(req)
            continue
        # Expiry is loud (a lane-log line AND the unclaimed mail) and short-
        # requeue-by-default: a request the lane never reached gets one fresh
        # window instead of silently dying on a busy box (a.3).
        if int(req.get("requeues") or 0) < requeues:
            try:
                new = dict(req)
                new.pop("id", None)
                from directive_queue_mcp import ids
                new.update({"type": "request",
                            "id": f"vr-{ids.new_id().lower()}",
                            "requested_at": _now(),
                            # the requeue is a fresh WAIT, not a fresh life:
                            # origin_at keeps the original filing clock.
                            "origin_at": req.get("origin_at")
                                         or req.get("requested_at") or _now(),
                            "requeues": int(req.get("requeues") or 0) + 1,
                            "requeue_of": req["id"]})
                close = {"type": "requeued", "id": req["id"], "install": holder,
                         "requeued_as": new["id"], "at": _now()}
                mark = getattr(ledger, "mark_requeued", None)
                if mark is not None:
                    # One guarded commit closes the original AND lands the
                    # copy: it can never stay claimable beside its requeue.
                    # False = the CAS saw a claim/close since our read - the
                    # request is someone else's problem now, not ours.
                    if mark(req["id"], holder, new):
                        verify_lane._lane_log(seams, settings,
                                              f"request {req['id']} expired unserved after "
                                              f"{timeout_s:g}s - requeued as {new['id']}")
                    else:
                        verify_lane._lane_log(seams, settings,
                                              f"request {req['id']} requeue skipped: "
                                              "no longer claimable")
                else:
                    # Ledgers without the atomic close (test fakes): the copy
                    # lands first so a failed close never loses the work, then
                    # the close record - best effort, logged when it fails.
                    ledger.append(new, f"verify: requeue {req['id']} as {new['id']}")
                    try:
                        ledger.append(close, f"verify: close {req['id']} requeued")
                    except Exception as close_exc:                  # noqa: BLE001
                        verify_lane._lane_log(seams, settings,
                                              f"request {req['id']} requeue close failed: "
                                              f"{close_exc} - original may stay claimable")
                    verify_lane._lane_log(seams, settings,
                                          f"request {req['id']} expired unserved after "
                                          f"{timeout_s:g}s - requeued as {new['id']}")
            except Exception as exc:                             # noqa: BLE001
                verify_lane._lane_log(seams, settings,
                                      f"request {req['id']} requeue failed: {exc}")
                live.append(req)
            continue
        try:
            marked = ledger.mark_unclaimed(req["id"], holder)
        except Exception:                        # noqa: BLE001 - retry next pass
            marked = False
        if marked:
            verify_lane._lane_log(seams, settings,
                                  f"request {req['id']} expired unclaimed after "
                                  f"{timeout_s:g}s (never served)")
            try:
                _seam(seams, "mail", _mailer(_config_env(settings)))(
                    req.get("requester") or "", "unclaimed",
                    json.dumps({"verify_request": req["id"], "status": "unclaimed",
                                "repo": req["repo"], "branch": req["branch"],
                                "sha": req["sha"], "timeout_s": timeout_s}))
            except Exception:                    # noqa: BLE001 - the marker stands
                pass
    # A claim whose run died mid-suite: its stale `started` marker becomes
    # `died: no outcome recorded` here (never raises; logs its failures). A
    # tick-killed marker instead comes down and the claim stands - it is
    # re-served by the own-claim pass below.
    verify_lane_started.sweep_requests(
        seams, settings, Path(workspace_root), holder, ledger, records, now)
    # A cloud peer's `started` marker vanishes with its one-shot container,
    # so the died-sweep above can never mature a cloud claim: a
    # [verify.cloud] peers claim older than orphan_after_min with no result
    # is closed `cloud-lost` here and requeued once to the Tower (P1.6).
    lost = verify_cloud_lane.sweep_orphans(
        settings, ledger, records, now, mail=getattr(seams, "mail", None))
    if lost:
        verify_lane._lane_log(
            seams, settings,
            f"cloud-orphan sweep: closed {lost} claim(s) as cloud-lost")
    # The sweep appended results the pre-sweep read cannot see - re-read
    # before deciding what is still this install's to serve.
    try:
        records = ledger.read()
    except Exception:                                            # noqa: BLE001
        pass
    free = _seam(seams, "free_ram", _free_ram)
    free_gb = float(free())
    floor_gb = _ram_floor(settings)
    # This install's own open claims first: a claim left standing by a
    # tick-kill (or any teardown before outcome) is this lane's work to
    # finish - the head stays eligible for THIS pass. A claim whose marker
    # still stands is a run in flight (or the sweep's to close), never a
    # re-serve.
    sd = state_dir if state_dir is not None \
        else getattr(settings, "state_dir", None)
    own = sorted(_fold(records).items(),
                 key=lambda kv: 0 if _priority_of(kv[1].get("request") or {},
                                                settings) == "urgent" else 1)
    for rid, slot in own:
        claim, req = slot.get("claim"), slot.get("request") or {}
        if not claim or claim.get("install") != holder or "result" in slot \
                or "unclaimed" in slot or not req or sd is None:
            continue
        if allowed is not None and str(req.get("repo") or "") not in allowed:
            continue                    # not this install's repo: the claim stands
        # The TTL binds a claim too: this install's own stale open claim is
        # closed `expired`, never re-served.
        if verify_lane_expiry.is_stale(req, now, ttl_s):
            marker_path = verify_lane_started.path_for(
                sd, req.get("repo"), req.get("branch"), req.get("sha"))
            verify_lane_started.remove_started(marker_path, reset_kills=True)
            _expire_stale(workspace_root, holder, settings, seams, ledger, req,
                          now, ttl_s)
            continue
        marker_path = verify_lane_started.path_for(
            sd, req.get("repo"), req.get("branch"), req.get("sha"))
        marker = verify_lane_started._read(marker_path)
        if marker is not None and not marker.get("tick_killed"):
            continue                    # a live or stale marker stands
        verify_lane_started.remove_started(marker_path)
        route = verify_router_ops.serve_route(seams, settings, workspace_root, req, sd)
        need = _request_need(records, req, holder, tier=_auto_tier(route))
        if not verify_lane_fit.fits(need, free_gb, floor_gb):
            verify_lane._lane_log(seams, settings,
                                  f"request {rid} deferred: needs {need:g} GB, "
                                  f"free {free_gb:g} GB")
            continue
        dec = heavy_gate.admit(
            settings, kind="verify", holder=holder, free_ram=free,
            log=lambda line: verify_lane._lane_log(seams, settings, line),
            pid_alive=getattr(seams, "pid_alive", None))
        if not dec.ok:
            _held(seams, settings, req, dec.reason)
            return None                   # held: our claim stands for the next pass
        try:
            return _run_request(workspace_root, holder, settings, seams, ledger,
                                req, state_dir=state_dir)
        finally:
            heavy_gate.release(settings, dec.lease)   # exactly the lease taken above
    try:
        from agentflow_loop import free_ramp
        # Free_Lane_Ramp review-triage: at gated+ a FLAG-predicted sha claims
        # later (never skipped); advisory passes the list through untouched.
        live = free_ramp.claim_order(settings, live, lambda r: str(r.get("sha") or ""))
    except Exception:                            # noqa: BLE001
        pass
    # Urgent ahead of every normal request, whatever the repo: the stable
    # harness sort only ranks external-vs-harness, so the urgent rank is
    # lifted here first (stamped priority and [verify_lane] urgent_prs alike).
    live.sort(key=lambda r: 0 if _priority_of(r, settings) == "urgent" else 1)
    live = harness_rows.order(live, settings, repo_of=lambda r: r.get("repo"),
                              priority_of=lambda r: _priority_of(r, settings))
    for req in live:                             # urgent first, then oldest
        # Route BEFORE the fit and the admission (Verify_Lane_Width P1): in
        # auto mode both size the DERIVED tier; shadow logs and changes nothing.
        route = verify_router_ops.serve_route(seams, settings, workspace_root, req, sd)
        if verify_fast_lane.skip_for_heavy(
                settings, route, str(req.get("repo") or "")):
            continue                             # the fast lane's: left open
        need = _request_need(records, req, holder, tier=_auto_tier(route))
        if not verify_lane_fit.fits(need, free_gb, floor_gb):
            verify_lane._lane_log(seams, settings,
                                  f"request {req['id']} deferred: needs {need:g} GB, "
                                  f"free {free_gb:g} GB")
            continue                             # never run a request under the floor
        dec = heavy_gate.admit(
            settings, kind="verify", holder=holder, free_ram=free,
            log=lambda line: verify_lane._lane_log(seams, settings, line),
            pid_alive=getattr(seams, "pid_alive", None))
        if not dec.ok:
            _held(seams, settings, req, dec.reason)
            return None                        # held: stays open, never claimed
        try:
            try:
                won = ledger.claim(req["id"], holder)
            except mailbox_relay.RelayError as exc:   # relay out of pushes:
                verify_lane._lane_log(seams, settings, f"request {req['id']} "
                                      f"passed over: claim raised RelayError: {exc}")
                continue                              # pass over, never crash
            if won:
                line = verify_lane_payload._request_claim_line(
                    req, priority=_priority_of(req, settings))
                verify_lane._lane_log(seams, settings, line)
                return _run_request(workspace_root, holder, settings, seams, ledger,
                                    req, state_dir=state_dir)
            verify_lane._lane_log(seams, settings, f"request {req['id']} "  # lost CAS
                                  "passed over: claim lost (taken or closed)")
        finally:
            heavy_gate.release(settings, dec.lease)   # exactly the lease taken above
    return None


def _held(seams, settings, req: dict, reason) -> None:
    """Name the held request (an urgent one held before the PR scan shows)."""
    from agentflow_loop import verify_lane
    verify_lane._lane_log(seams, settings, f"{_priority_of(req, settings)} request "
                          f"{req.get('id')} held: heavy-gate refused ({reason})")


def _request_need(records, req: dict, holder: str, tier=None) -> float:
    """The free GB a request's suite needs on THIS install: this install's own
    measured footprint for (repo, tier) when one exists - a peer's bigger
    machine never sizes this box's floor (a.5) - else the request's stamped
    floor. `tier` is the router's run tier when it differs from the stamp
    (an unmeasured one takes that tier's default footprint)."""
    stamped = str(req.get("tier") or "full")
    try:
        measured = suite_footprint_gb(
            records, str(req.get("repo") or ""), str(tier or stamped),
            install=holder)
    except Exception:                                            # noqa: BLE001
        measured = None
    if measured:
        return float(measured)
    if tier and tier != stamped:
        return footprint_need_gb(None, tier)
    try:
        return float(req.get("min_free_ram_gb") or 0)
    except (TypeError, ValueError):
        return 0.0


def _auto_tier(route):
    return route.run_tier if route is not None and route.mode == "auto" else None


def _priority_of(req: dict, settings) -> str:
    """The request's effective queue priority: its stamped `priority`, or
    "urgent" when its PR is in `[verify_lane] urgent_prs` - the escape hatch
    for an unlabelled hard-stop fix."""
    if str(req.get("priority") or "") == "urgent":
        return "urgent"
    cfg = getattr(settings, "verify_lane", None)
    raw = cfg.get("urgent_prs") if isinstance(cfg, dict) else None
    if isinstance(raw, (list, tuple)) and req.get("pr") is not None:
        try:
            if int(req["pr"]) in {int(n) for n in raw}:
                return "urgent"
        except (TypeError, ValueError):
            pass
    return str(req.get("priority") or "")
