"""The cloud verify peer (Verify_Cloud_Lane directive, P1): a linux install
may serve the shared verify-request ledger as a peer, so full-suite verifies
of allowlisted repos stop queueing behind the Tower's heavy-test slot.

Everything here is dark by default: `[verify.cloud]` absent or `serve` unset
changes nothing anywhere; a malformed value reads as off and never raises.
The lane-side pieces in this module:

- `serves` - the per-request serve filter the cloud install's `_serve_request`
  applies (only when `serve` is literally true AND the platform is linux).
- the remote stop flag - an append-only tombstone log on the same relay
  branch as the ledger (CLOUD_STOP_PATH, a sibling of REQUESTS_PATH), so a
  one-shot container whose local state vanished with it still sees `stop`.
- `sweep_orphans` - the Tower-side close of a cloud claim whose container
  died mid-suite (the died-sweep cannot see it: the `started` marker vanishes
  with the container).
- `status_text`/`set_stopped` - `agentflow verify cloud status|stop|resume`.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

from agentflow_loop.verify_ledger import _age_s, _fold, _now, open_requests

# The remote stop flag: one `{"stopped": bool, "at", "by"}` line per append;
# Branch has no delete, so the flag is a tombstone log and the LATEST line
# wins - `stop` appends true, `resume` appends false, nothing is removed.
CLOUD_STOP_PATH = "verify/cloud-stop.jsonl"
CLOUD_LOST = "cloud-lost"
ORPHAN_AFTER_MIN = 45.0        # [verify.cloud] orphan_after_min default


def _cloud(settings) -> dict:
    """The `[verify.cloud]` sub-table of the permissive `[verify]` dict;
    a missing or malformed value is {} - off, never an error."""
    cfg = getattr(settings, "verify", None)
    if not isinstance(cfg, dict):
        return {}
    cloud = cfg.get("cloud")
    return cloud if isinstance(cloud, dict) else {}


def _str_list(raw) -> tuple:
    """A config list of non-empty strings; anything else is ()."""
    if not isinstance(raw, (list, tuple)):
        return ()
    return tuple(str(r).strip() for r in raw if isinstance(r, str) and r.strip())


def serve_enabled(settings) -> bool:
    """`[verify.cloud] serve` literally true - the ONLY key the serve filter
    reads (`accept` is Tower-side evidence and never consults it)."""
    return _cloud(settings).get("serve") is True


def auto_enabled(settings) -> bool:
    """`[verify.cloud] auto` literally true - auto-stamp cloud_ok at filing."""
    return _cloud(settings).get("auto") is True


def cloud_repos(settings) -> tuple:
    """`[verify.cloud] repos`, DEFAULT-DENY: absent/empty/malformed serves
    nothing."""
    return _str_list(_cloud(settings).get("repos"))


def cloud_peers(settings) -> tuple:
    """`[verify.cloud] peers`: install names whose cloud claims the Tower
    sweeps (and whose results P2 may accept)."""
    return _str_list(_cloud(settings).get("peers"))


def orphan_after_s(settings) -> float:
    try:
        return max(0.0, float(_cloud(settings).get("orphan_after_min",
                                                  ORPHAN_AFTER_MIN))) * 60.0
    except (TypeError, ValueError):
        return ORPHAN_AFTER_MIN * 60.0


def check_cloud_ok(repo: str, settings) -> None:
    """`--cloud-ok` may only stamp a repo the filer's own `[verify.cloud]
    repos` allowlists - anything else raises ValueError."""
    if str(repo) not in cloud_repos(settings):
        raise ValueError(f"--cloud-ok refused: {repo} is outside this "
                         "install's [verify.cloud] repos allowlist")


def serves(settings, req: dict, *, platform: str, stopped: bool) -> tuple[bool, str]:
    """(True, "") only when this install may serve `req` as a cloud peer:
    serve literally true, not stopped, linux, `tier` resolves full, the
    request is stamped `cloud_ok`, its repo is allowlisted and protected
    nowhere. Else (False, <the one reason it may not>). The caller applies
    this only on linux; on a non-linux install `serve = true` logs once and
    the requests are served as they always were."""
    if not serve_enabled(settings):
        return False, "cloud serve off"
    if stopped:
        return False, "remote stop flag set"
    if not str(platform).startswith("linux"):
        return False, f"install is not linux ({platform})"
    from agentflow_loop import verify_lane_pr_scan
    if verify_lane_pr_scan.allowed_repos(settings) is None:
        return False, ("no explicit [verify_lane] repos - the lane's "
                       "default-open allow-list is unsafe for a cloud peer")
    if str(req.get("tier") or "full") != "full":
        return False, "not a full-tier request"
    if req.get("cloud_ok") is not True:
        return False, "not stamped cloud_ok"
    repo = str(req.get("repo") or "")
    if repo not in cloud_repos(settings):
        return False, f"{repo} outside [verify.cloud] repos"
    from agentflow_loop import merge_ready
    if repo in merge_ready.PROTECTED \
            or repo in set(getattr(settings, "protected", None) or ()):
        return False, f"{repo} is protected"
    return True, ""


# ---- the remote stop flag -------------------------------------------------------------------

def stop_state(ledger) -> dict:
    """The flag's latest line as a state dict. Fails CLOSED: no branch, a
    fetch error, or a latest line that does not parse all read as stopped;
    an absent file (or a branch that does not exist yet) is not stopped."""
    branch = getattr(ledger, "branch", None)
    if branch is None:
        return {"stopped": True, "reason": "no relay branch"}
    try:
        tip = branch.fetch()
    except Exception as exc:                                # noqa: BLE001
        return {"stopped": True, "reason": f"relay unreadable: {exc}"}
    body = branch.read(CLOUD_STOP_PATH, tip) if tip else ""
    lines = [ln for ln in str(body).splitlines() if ln.strip()]
    if not lines:
        return {"stopped": False}
    try:
        rec = json.loads(lines[-1])
    except ValueError:
        return {"stopped": True, "reason": "unparsable latest line"}
    if not isinstance(rec, dict) or not isinstance(rec.get("stopped"), bool):
        return {"stopped": True, "reason": "unparsable latest line"}
    return {"stopped": rec["stopped"], "at": rec.get("at"), "by": rec.get("by")}


def stopped(ledger) -> bool:
    """The bool the serve filter wants - `stop_state` projected."""
    return bool(stop_state(ledger).get("stopped"))


def set_stopped(ledger, flag: bool, *, by: str = "") -> dict:
    """`agentflow verify cloud stop|resume`: append the tombstone line."""
    rec = {"stopped": bool(flag), "at": _now(), "by": str(by or "unknown")}
    ledger.branch.append(CLOUD_STOP_PATH, [rec],
                         f"verify cloud: {'stop' if flag else 'resume'}")
    return rec


# ---- the Tower-side orphan sweep --------------------------------------------------------------

def _orphan_mail(mail, settings, req: dict, rid: str) -> None:
    """The second-loss mail: the requester hears the request is dead, not
    silently dropped. Never raises."""
    send = mail
    if send is None:
        from agentflow_loop.verify_lane_requests import _config_env, _mailer
        try:
            send = _mailer(_config_env(settings))
        except Exception:                                   # noqa: BLE001
            return
    try:
        send(str(req.get("requester") or ""), "verdict",
             json.dumps({"verify_request": rid, "status": CLOUD_LOST,
                         "repo": req.get("repo"), "branch": req.get("branch"),
                         "sha": req.get("sha"),
                         "reason": "cloud peer lost mid-suite"}))
    except Exception:                                       # noqa: BLE001
        pass


def sweep_orphans(settings, ledger, records, now=None, *, mail=None) -> int:
    """Close cloud claims past `orphan_after_min` with no result: ONE
    `cloud-lost` result under the Tower's name (first-wins, so a late cloud
    result no longer counts) plus ONE requeue to the Tower (`cloud_ok`
    explicitly false) - in ONE guarded `close_claimed` commit that requires
    the claim to still be unanswered. A request that already IS a cloud-loss
    requeue (explicit `cloud_ok: false`) is closed but not requeued again;
    its requester is mailed. The count closed."""
    peers = set(cloud_peers(settings))
    if not peers:
        return 0
    holder = str(getattr(settings, "name", "") or "verify-lane")
    after_s = orphan_after_s(settings)
    now = now or datetime.now(timezone.utc)
    closed = 0
    for rid, slot in _fold(records or []).items():
        req, claim = slot.get("request") or {}, slot.get("claim") or {}
        if not req or not claim or str(claim.get("install") or "") not in peers:
            continue
        if any(k in slot for k in ("result", "unclaimed", "requeued")):
            continue
        if _age_s(claim.get("at"), now) <= after_s:
            continue
        result = {"type": "result", "id": rid, "install": holder,
                  "repo": req.get("repo"), "branch": req.get("branch"),
                  "sha": req.get("sha"), "requested_sha": req.get("sha"),
                  "outcome": CLOUD_LOST, "safe": False, "counts": {},
                  "reasons": ["cloud peer lost mid-suite"],
                  "duration_s": 0.0, "tail": "",
                  "tier": req.get("tier") or "full", "files_checked": 0,
                  "at": _now()}
        new = None
        if req.get("cloud_ok") is not False:
            new = dict(req)
            new.pop("id", None)
            from directive_queue_mcp import ids
            new.update({"type": "request",
                        "id": f"vr-{ids.new_id().lower()}",
                        "requested_at": _now(), "cloud_ok": False,
                        "requeues": int(req.get("requeues") or 0) + 1,
                        "requeue_of": rid})
        try:
            done = ledger.close_claimed(rid, holder, result, new)
        except Exception:                                   # noqa: BLE001
            continue                          # ledger error: retry next pass
        if done:
            closed += 1
            if new is None:
                _orphan_mail(mail, settings, req, rid)
    return closed


# ---- `agentflow verify cloud status` ----------------------------------------------------------

def _fmt_age(seconds: float) -> str:
    return f"{seconds / 3600:.1f}h" if seconds >= 3600 else f"{seconds / 60:.0f}m"


def status_text(settings, ledger, *, now=None) -> str:
    """The read-only `verify cloud status` render: the flags, the allowlist,
    open cloud_ok requests with age, and peer claims with orphan status."""
    cfg = _cloud(settings)
    state = stop_state(ledger)
    flag = "STOPPED" if state.get("stopped") else "not stopped"
    if state.get("at") or state.get("by"):
        flag += f" (latest {state.get('at') or '?'} by {state.get('by') or '?'})"
    if state.get("reason"):
        flag += f" ({state['reason']})"
    lines = ["verify cloud:",
             f"  serve: {'on' if serve_enabled(settings) else 'off'}   "
             f"accept: {'on' if cfg.get('accept') is True else 'off'}   "
             f"auto: {'on' if auto_enabled(settings) else 'off'}",
             f"  stop flag: {flag}",
             f"  allowlist: {', '.join(cloud_repos(settings)) or '(empty)'}",
             f"  peers: {', '.join(cloud_peers(settings)) or '(none)'}"]
    sd = getattr(settings, "state_dir", None)
    if sd:
        from pathlib import Path
        off = Path(sd) / "verify-cloud.off"
        st_path = Path(sd) / "verify-cloud-audit.json"
        if off.exists():
            lines.append("  breaker: TRIPPED (verify-cloud.off)")
        elif st_path.is_file():
            try:
                st = json.loads(st_path.read_text(encoding="utf-8"))
                lines.append(f"  audit: agreements={int(st.get('agreements') or 0)} "
                             f"divergences={int(st.get('divergences') or 0)}")
            except (OSError, ValueError, TypeError):
                lines.append("  audit: corrupt")
    try:
        records = ledger.read()
    except Exception as exc:                                # noqa: BLE001
        return "\n".join(lines + [f"  ledger unreadable: {exc}"])
    now = now or datetime.now(timezone.utc)
    after_s = orphan_after_s(settings)
    lines.append("  open cloud_ok requests:")
    for req in open_requests(records):
        if req.get("cloud_ok") is True:
            lines.append(f"    {req['id']} {req.get('repo')}/"
                         f"{req.get('branch')}@{str(req.get('sha'))[:7]} "
                         f"age {_fmt_age(_age_s(req.get('requested_at'), now))}")
    lines.append("  cloud claims:")
    peers = set(cloud_peers(settings))
    for rid, slot in _fold(records).items():
        claim = slot.get("claim") or {}
        if not claim or str(claim.get("install") or "") not in peers:
            continue
        age = _age_s(claim.get("at"), now)
        req = slot.get("request") or {}
        status = "answered" if "result" in slot \
            else "ORPHANED" if age > after_s else "open"
        lines.append(f"    {rid} {req.get('repo')}/{req.get('branch')} "
                     f"by {claim.get('install')} age {_fmt_age(age)} {status}")
    return "\n".join(lines)
