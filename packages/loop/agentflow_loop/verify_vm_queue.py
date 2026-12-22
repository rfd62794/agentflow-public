"""Start the verify VM when cloud verify requests are queued (Robert, 2026-12-13: "I'm not
saying stop to verifying I'm saying don't let it run when it's not being used"; RULES.md,
"Idle by default, cheapest first", F-19).

`agentflow verify cloud vm-ensure-for-queue`, and the same check from every requester lane
pass when `[verify.cloud.gcp] auto_start = true` (default false; `lane_hook`, called from
`verify_lane.run_one` before the lane lock, so it runs while a gate holds the lock too). The
VM powers itself off when idle (`tools/cloud/vm_idle_shutdown.py`); this is the other half:
it starts the VM only when the shared ledger holds open requests the VM would serve
(`cloud_ok`, full tier, in `[verify.cloud] repos`, not protected) and the oldest has waited
`[verify.cloud] slow_wait_min` minutes (default 30), so the Tower gets the first chance.

Guards, in order: no due request (skip, no gcloud call); the remote stop flag (skip); the
budget guard's label `cost-guard-stopped` (refuse); a hold for a serve that is not claiming
(refuse); a start less than 10 minutes ago (back off). The lane hook also asks at most once
per 2 minutes; a check that finds a due request fetches the relay twice (the ledger, then the
stop flag), one with nothing due once.

**Serve not claiming.** Judged per boot, from the instance's own `lastStartTimestamp` (L), so
several requesters share one view and a start that never booted does not count:

- RUNNING more than 10 minutes (the boot grace) while an eligible request was open since
  before L + grace, with no peer claim since L, none in flight and no peer result in the last
  5 minutes: a stall at once.
- Stopped, with L later than the newest peer claim and an eligible request older than L: that
  boot failed. Two failed boots (distinct L values, none older than the probe interval, no
  peer claim after them) are a stall.

A stall holds every auto-start, never permanently: it lifts on a peer claim made after the
failed boot started, on `vm-up`, or after the probe interval (`[verify.cloud.gcp]
probe_hours`, default 6), which allows a probe start. A broken serve so costs at most two
boots per probe interval, each at most about 40 minutes (the 20-minute idle limit, at most 15
more while the serve's unit reads active, the boot and a check). No ssh.

State: `<state_dir>/verify-vm/ensure.json` (`hook_at`, `started_at`, `failed_boots`, `held`,
`logged`).
"""

from __future__ import annotations

import json
import math
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from agentflow_loop import verify_cloud_lane, verify_vm
from agentflow_loop.verify_ledger import _age_s, _fold, open_requests

START_BACKOFF_S = 600.0       # at most one start per 10 minutes (rate limit only)
BOOT_GRACE_S = 600.0          # a boot younger than this has not had its chance to claim
RESULT_QUIET_S = 300.0        # a peer result this recent: the serve is working
FAILED_BOOTS_HOLD = 2         # failed boots (stopped without a claim) before a hold
PROBE_HOURS = 6.0             # [verify.cloud.gcp] probe_hours default
CHECK_EVERY_S = 120.0         # the lane hook asks the ledger and gcloud at most this often
LOG_EVERY_S = 1800.0          # the lane hook repeats a standing error, refusal or hold this often
LANE_TIMEOUT_S = 30.0         # gcloud timeout inside the lane pass
SLOW_WAIT_MIN = 30.0          # [verify.cloud] slow_wait_min default (docs/VERIFY.md)
KEEP_BOOTS = 4                # failed boot times kept in ensure.json
STATE_REL = Path("verify-vm") / "ensure.json"

OK, ERROR, REFUSED, STALLED = 0, 1, 2, 3


def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def auto_start_enabled(settings) -> bool:
    """`[verify.cloud.gcp] auto_start` literally true."""
    return verify_vm.gcp_table(settings).get("auto_start") is True


def slow_wait_s(settings) -> float:
    """`[verify.cloud] slow_wait_min` in seconds (default 30 minutes; a bad value is 30)."""
    raw = verify_cloud_lane._cloud(settings).get("slow_wait_min", SLOW_WAIT_MIN)
    ok = _num(raw) is not None and raw >= 0
    return (float(raw) if ok else SLOW_WAIT_MIN) * 60.0


def probe_s(settings) -> float:
    """`[verify.cloud.gcp] probe_hours` in seconds (default 6; 1 to 168, else 6)."""
    raw = _num(verify_vm.gcp_table(settings).get("probe_hours"))
    return (raw if raw is not None and 1 <= raw <= 168 else PROBE_HOURS) * 3600.0


def open_cloud_requests(settings, records) -> list[dict]:
    """Open (unclaimed) requests the VM would serve, mirroring `verify_cloud_lane.serves()`
    on the request side: full tier, `cloud_ok`, in `[verify.cloud] repos`, not protected."""
    from agentflow_loop import merge_ready
    repos = set(verify_cloud_lane.cloud_repos(settings))
    protected = set(merge_ready.PROTECTED) | set(getattr(settings, "protected", None) or ())
    return [r for r in open_requests(records or [])
            if r.get("cloud_ok") is True and str(r.get("repo") or "") in repos
            and str(r.get("repo") or "") not in protected
            and str(r.get("tier") or "full") == "full"]


def peer_activity(settings, records, now) -> dict:
    """{claim_at, result_at, in_flight}: epoch of the newest `[verify.cloud] peers` claim and
    result (None when none) and the peer claims still unanswered."""
    peers = set(verify_cloud_lane.cloud_peers(settings))
    t = now.timestamp()
    out = {"claim_at": None, "result_at": None, "in_flight": 0}
    for slot in _fold(records or []).values():
        claim = slot.get("claim") or {}
        if claim and str(claim.get("install") or "") in peers:
            out["claim_at"] = _newer(out["claim_at"], t - _age_s(claim.get("at"), now))
            if not any(k in slot for k in ("result", "unclaimed", "requeued")):
                out["in_flight"] += 1
        result = slot.get("result") or {}
        if result and str(result.get("install") or "") in peers:
            out["result_at"] = _newer(out["result_at"], t - _age_s(result.get("at"), now))
    return out


def _newer(best: float | None, at: float) -> float | None:
    if not math.isfinite(at):
        return best
    return at if best is None or at > best else best


# ---- state ----------------------------------------------------------------------------------

def _state_path(settings, state_dir=None) -> Path | None:
    sd = state_dir if state_dir is not None else getattr(settings, "state_dir", None)
    return Path(sd) / STATE_REL if sd else None


def _load(path: Path | None) -> dict:
    if path is None:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(path: Path | None, data: dict) -> None:
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".ensure-", dir=path.parent)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, sort_keys=True)
        os.replace(tmp, path)
    except OSError:
        pass                                    # best effort: the next pass decides again


def clear_stall(settings, state_dir=None) -> None:
    """`vm-up` (an overseer's explicit start) lifts a hold and forgets the failed boots."""
    path = _state_path(settings, state_dir)
    data = _load(path)
    found = [k for k in ("held", "failed_boots") if data.pop(k, None) is not None]
    if found:
        _save(path, data)


def _boots(state: dict) -> list[float]:
    raw = state.get("failed_boots")
    return [b for b in (_num(x) for x in raw) if b is not None] \
        if isinstance(raw, list) else []


def _note_claims(state: dict, claim_at: float | None) -> None:
    """A peer claim made after a boot started ends the run of failed boots before it, and
    lifts a hold whose failed boot started before it (both on the cloud's clocks)."""
    if claim_at is None:
        return
    kept = [b for b in _boots(state) if b > claim_at]
    if kept:
        state["failed_boots"] = kept
    else:
        state.pop("failed_boots", None)
    held = state.get("held")
    if isinstance(held, dict):
        boot = _num(held.get("boot"))
        if boot is None or claim_at >= boot:
            state.pop("held")


def _fail_boot(state: dict, boot: float) -> None:
    boots = sorted(set(_boots(state)) | {boot})[-KEEP_BOOTS:]
    state["failed_boots"] = boots


def _hold(state: dict, t: float, boot: float, why: str) -> str:
    state["held"] = {"at": t, "boot": boot, "reason": why}
    return f"vm-ensure-for-queue: serve not claiming: {why}"


def _stalled_running(start: float | None, t: float, oldest_at: float, act: dict) -> bool:
    """This boot is past its grace with a request waiting since before it should have been
    claimed, and the peers show no sign of work since the boot."""
    return (start is not None and t - start > BOOT_GRACE_S
            and oldest_at < start + BOOT_GRACE_S
            and (act["claim_at"] is None or act["claim_at"] < start)
            and act["in_flight"] == 0
            and (act["result_at"] is None or t - act["result_at"] > RESULT_QUIET_S))


def _failed_stopped(start: float | None, oldest_at: float, act: dict) -> bool:
    """The last boot ended without a peer claim while a request waited from before it."""
    return (start is not None and oldest_at < start
            and (act["claim_at"] is None or act["claim_at"] < start))


# ---- the check ------------------------------------------------------------------------------

def ensure_for_queue(settings, ledger, records=None, *, run=verify_vm.run_gcloud, now=None,
                     state_dir=None, say=print, timeout_s: float | None = None) -> int:
    """0 = nothing to do, started, or running; 1 = error; 2 = refused (config, budget label,
    no peers); 3 = serve not claiming (a hold, new or standing)."""
    try:
        cfg = verify_vm.load_config(settings)
    except verify_vm.VmConfigError as exc:
        say(f"vm-ensure-for-queue: {exc}")
        return REFUSED
    if ledger is None:
        say("vm-ensure-for-queue: this install has no mailbox relay (no verify ledger)")
        return REFUSED
    if not verify_cloud_lane.cloud_peers(settings):
        say("vm-ensure-for-queue: refused: no [verify.cloud] peers, so whether the VM's serve "
            "claims anything cannot be checked")
        return REFUSED
    if records is None:
        try:
            records = ledger.read()
        except Exception as exc:                            # noqa: BLE001
            say(f"vm-ensure-for-queue: ledger unreadable: {exc}")
            return ERROR
    now = now or datetime.now(UTC)
    t = now.timestamp()
    path = _state_path(settings, state_dir)
    state = _load(path)
    act = peer_activity(settings, records, now)
    _note_claims(state, act["claim_at"])
    waiting = open_cloud_requests(settings, records)
    ages = [a for a in (_age_s(r.get("requested_at"), now) for r in waiting)
            if math.isfinite(a)]
    if not ages:
        _save(path, state)
        say("vm-ensure-for-queue: no open cloud_ok requests; nothing to start")
        return OK
    oldest = max(ages)
    oldest_at = t - oldest
    waits = f"{len(waiting)} open cloud request(s) (oldest {oldest / 60:.0f} min)"
    due_s = slow_wait_s(settings)
    if oldest < due_s:
        _save(path, state)
        say(f"vm-ensure-for-queue: {waits}; the VM starts once one has waited "
            f"{due_s / 60:.0f} min (slow_wait_min)")
        return OK
    if verify_cloud_lane.stopped(ledger):                    # fetches the relay branch
        _save(path, state)
        say("vm-ensure-for-queue: the remote stop flag is set; not starting the VM")
        return OK
    info = verify_vm.describe(cfg, run, timeout_s or verify_vm.GCLOUD_TIMEOUT_S)
    status = info["status"]
    if status.startswith("ERROR"):
        _save(path, state)
        say(f"vm-ensure-for-queue: {cfg.instance}: {status}")
        return ERROR
    start = verify_vm.epoch(info["last_start"])
    held = state.get("held") if isinstance(state.get("held"), dict) else None
    lift = "it is not started again until a peer claims, an overseer runs vm-up, or the " \
           f"{probe_s(settings) / 3600:g} h probe interval passes"
    rc, line = _decide(state, cfg, status, info, start, t, oldest_at, act, held, waits, lift,
                       probe_s(settings))
    if rc is not None:
        _save(path, state)
        say(line)
        return rc
    last = _num(state.get("started_at"))
    if last is not None and 0 <= t - last < START_BACKOFF_S:
        _save(path, state)
        say(f"vm-ensure-for-queue: started {(t - last) / 60:.0f} min ago; backing off "
            f"({START_BACKOFF_S / 60:.0f} min between starts)")
        return OK
    out = run(["compute", "instances", "start", *verify_vm._where(cfg), "--async"],
              timeout_s or 120)
    if out["rc"] != 0:
        _save(path, state)
        say(f"vm-ensure-for-queue: start failed: {verify_vm._err(out)}")
        return ERROR
    state["started_at"] = t
    _save(path, state)
    say(f"vm-ensure-for-queue: start sent: {cfg.instance} for {waits}{line or ''}")
    return OK


def _decide(state, cfg, status, info, start, t, oldest_at, act, held, waits, lift, probe):
    """(rc, line) to stop here, or (None, suffix) to go on to the start."""
    name = cfg.instance
    if status == "RUNNING":
        if held:
            return STALLED, (f"vm-ensure-for-queue: {name} RUNNING; still held: "
                             f"{held.get('reason')}")
        if _stalled_running(start, t, oldest_at, act):
            _fail_boot(state, start)
            return STALLED, _hold(state, t, start, (
                f"{name} RUNNING {(t - start) / 60:.0f} min since its last start, {waits}, "
                f"no peer claim since that start; {lift}"))
        return OK, f"vm-ensure-for-queue: {name} RUNNING; {act['in_flight']} in flight"
    if status not in verify_vm.STOPPED:
        return OK, f"vm-ensure-for-queue: {name} is {status}; the next check decides"
    stopped_by = verify_vm.budget_stopped(info)
    if stopped_by is not None:
        return REFUSED, (f"vm-ensure-for-queue: refused: {name} carries "
                         f"{verify_vm.BUDGET_LABEL}={stopped_by} (the budget guard stopped "
                         f"it); {waits} wait for the Tower or for an overseer")
    if held:
        at = _num(held.get("at"))
        if at is not None and 0 <= t - at < probe:
            return STALLED, (f"vm-ensure-for-queue: not restarting {name}: "
                             f"{held.get('reason')}")
        state.pop("held")
        return None, f" (probe start after {probe / 3600:g} h held)"
    recent = [b for b in _boots(state) if t - b <= probe]
    if _failed_stopped(start, oldest_at, act) and start not in recent and t - start <= probe:
        _fail_boot(state, start)
        recent.append(start)
        if len(recent) >= FAILED_BOOTS_HOLD:
            return STALLED, _hold(state, t, start, (
                f"{waits}; {name} {status} after {len(recent)} boots with no peer claim; "
                f"{lift}"))
    return None, ""


# ---- the lane pass --------------------------------------------------------------------------

def _repeat_quiet(settings, state_dir, rc: int, now) -> bool:
    """True when the lane hook logged this same standing outcome less than LOG_EVERY_S ago;
    otherwise records this one and returns False."""
    path = _state_path(settings, state_dir)
    state = _load(path)
    t = (now or datetime.now(UTC)).timestamp()
    rec = state.get("logged") if isinstance(state.get("logged"), dict) else {}
    at = _num(rec.get("at"))
    if rec.get("rc") == rc and at is not None and 0 <= t - at < LOG_EVERY_S:
        return True
    state["logged"] = {"rc": rc, "at": t}
    _save(path, state)
    return False


def _throttled(settings, state_dir, now, *, mark: bool) -> bool:
    path = _state_path(settings, state_dir)
    state = _load(path)
    t = now.timestamp()
    last = _num(state.get("hook_at"))
    if last is not None and 0 <= t - last < CHECK_EVERY_S:
        return True
    if mark:
        state["hook_at"] = t
        _save(path, state)
    return False


def lane_pass(settings, ledger, records=None, *, run=None, log=print, state_dir=None,
              now=None) -> None:
    """At most once per CHECK_EVERY_S: the check, never raising, gcloud capped at
    LANE_TIMEOUT_S. Logs a start; an error, refusal or hold at most once per LOG_EVERY_S."""
    lines = []
    try:
        now = now or datetime.now(UTC)
        if _throttled(settings, state_dir, now, mark=True):
            return
        rc = ensure_for_queue(settings, ledger, records, run=run or verify_vm.run_gcloud,
                              now=now, state_dir=state_dir, say=lines.append,
                              timeout_s=LANE_TIMEOUT_S)
        acted = any("start sent:" in ln for ln in lines)
        if not acted and (rc == OK or _repeat_quiet(settings, state_dir, rc, now)):
            return
    except Exception as exc:                                # noqa: BLE001
        log(f"vm-ensure-for-queue failed: {type(exc).__name__}: {exc}")
        return
    for ln in lines:
        log(ln)


def lane_hook(settings, state_dir, seams=None, log=print) -> None:
    """`verify_lane.run_one`'s hook, before the lane lock: off unless `auto_start`; the
    throttle is read before the ledger is opened, so most passes cost one small file read."""
    try:
        if not auto_start_enabled(settings):
            return
        clock = getattr(seams, "now", None)
        now = clock() if callable(clock) else clock
        now = now if isinstance(now, datetime) else datetime.now(UTC)
        if _throttled(settings, state_dir, now, mark=False):
            return
        ledger = getattr(seams, "ledger", None)
        if ledger is None:
            from agentflow_loop import verify_lane
            ledger = verify_lane.default_ledger(settings)
    except Exception as exc:                                # noqa: BLE001
        log(f"vm-ensure-for-queue failed: {type(exc).__name__}: {exc}")
        return
    lane_pass(settings, ledger, None, run=getattr(seams, "gcloud", None), log=log,
              state_dir=state_dir, now=now)


def main(settings, ledger, run=verify_vm.run_gcloud) -> int:
    if ledger is None:
        from agentflow_loop import verify_lane
        ledger = verify_lane.default_ledger(settings)
    return ensure_for_queue(settings, ledger, run=run)
