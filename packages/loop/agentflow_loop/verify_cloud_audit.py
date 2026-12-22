"""Keyed sampling, burn-in gate, and divergence comparison for cloud verify
(Verify_Cloud_Lane P2.4 + Robert fast-track #867673).
"""

from __future__ import annotations

import hashlib
import hmac
from pathlib import Path

from agentflow_loop import ledgers, verify_cloud_lane, verify_ledger
from agentflow_loop.verify_cloud_audit_state import (  # noqa: F401 - re-exported
    BREAKER_FILE, DIVERGENCE_FILE, KEY_FILE, STATE_FILE, ensure_state,
    now_iso, trip_breaker, trip_if_cloud, write_json,
)

AUDIT_REQUESTER = "agentflow-cloud-audit"
POST_BURN_IN_FLOOR = 0.10
POST_BURN_IN_AGREEMENTS = 20
_NON_VERDICTS = frozenset({"moved", "cloud-lost", "queue-timeout",
                           "resource-kill", "verify-error", "inconclusive", "expired"})


def burn_in_days(settings) -> float:
    """[verify.cloud] burn_in_days (default 0 per #867673; honors >0)."""
    raw = verify_cloud_lane._cloud(settings).get("burn_in_days", 0)
    if isinstance(raw, bool):
        return 0.0
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return 0.0


def sample_rate(settings) -> float:
    """[verify.cloud] sample_rate (default 0.0 per #867673; malformed fails closed to 1.0)."""
    cfg = verify_cloud_lane._cloud(settings)
    if "sample_rate" not in cfg:
        return 0.0
    raw = cfg["sample_rate"]
    if isinstance(raw, bool):
        return 1.0
    try:
        return max(0.0, min(1.0, float(raw)))
    except (TypeError, ValueError):
        return 1.0


def sampled(key: bytes, repo: str, sha: str, result_id: str, rate: float) -> bool:
    """Deterministic Tower-keyed HMAC draw in [0, 1) compared against `rate`."""
    if rate <= 0.0:
        return False
    if rate >= 1.0:
        return True
    msg = f"{repo}\0{sha}\0{result_id}".encode("utf-8")
    digest = hmac.new(key, msg, hashlib.sha256).digest()
    draw = int.from_bytes(digest[:8], "big") / float(1 << 64)
    return draw < rate


def file_audit_request(ledger, req: dict, res: dict) -> dict | None:
    """File a Tower-only (`cloud_ok: false`) verify request once per (repo, sha)."""
    if ledger is None:
        return None
    repo = str(res.get("repo") or req.get("repo") or "")
    sha = str(res.get("sha") or req.get("sha") or "")
    branch = str(req.get("branch") or res.get("branch") or "")
    if not (repo and sha and branch):
        return None
    try:
        for rec in ledger.read():
            if rec.get("type") == "request" and rec.get("repo") == repo \
                    and rec.get("sha") == sha and rec.get("requester") == AUDIT_REQUESTER:
                return None
        return verify_ledger.request(
            ledger, repo, f"{branch}@{sha}", requester=AUDIT_REQUESTER,
            pr=req.get("pr"), base=str(req.get("base") or "main"),
            tier="full", cloud_ok=False, auto_stamp=False)
    except Exception:                                                    # noqa: BLE001
        return None


def gate(settings, req: dict, res: dict, *, ledger=None, now=None) -> tuple[bool, str]:
    """Burn-in, agreement-count, divergence, and HMAC sampling gate."""
    sd = getattr(settings, "state_dir", None)
    ok, why, key, state = ensure_state(sd, now=now)
    if not ok or key is None or state is None:
        return False, why
    if int(state.get("divergences") or 0) > 0:
        return False, "audit divergence recorded"
    b_days = burn_in_days(settings)
    elapsed_days = verify_ledger._age_s(state["first_enabled_at"], now) / 86400.0
    in_burn_in = b_days > 0 and elapsed_days < b_days
    if in_burn_in:
        eff_rate = 1.0
    else:
        cfg_rate = sample_rate(settings)
        eff_rate = max(POST_BURN_IN_FLOOR, cfg_rate) if b_days > 0 else cfg_rate
    if not in_burn_in and b_days > 0 and int(state.get("agreements") or 0) < POST_BURN_IN_AGREEMENTS:
        file_audit_request(ledger, req, res)
        return False, f"burn-in agreements {state.get('agreements', 0)}/{POST_BURN_IN_AGREEMENTS}"
    if sampled(key, str(res.get("repo") or ""), str(res.get("sha") or ""),
               str(res.get("id") or ""), eff_rate):
        file_audit_request(ledger, req, res)
        return False, "in burn-in (rate 1.0)" if in_burn_in else "sampled for Tower audit"
    return True, ""


def compare(settings, cloud_res: dict, tower_res: dict, *, mail=None, now=None) -> str:
    """Compare a cloud result against a Tower Windows result; update audit state
    or trip the breaker on divergence."""
    outcome = str(tower_res.get("outcome") or "")
    if outcome in _NON_VERDICTS:
        return "ignored"
    sd = getattr(settings, "state_dir", None)
    ok, _why, _key, state = ensure_state(sd, now=now)
    if not ok or state is None:
        return "ignored"
    key_id = f"{tower_res.get('repo')}@{tower_res.get('sha')}"
    if tower_res.get("safe") is True and outcome == "safe":
        if not state.setdefault("audited", {}).get(key_id):
            state["agreements"] = int(state.get("agreements") or 0) + 1
            state["audited"][key_id] = {"status": "agreement", "at": now_iso(now)}
            write_json(Path(sd) / STATE_FILE, state)
        return "agreement"
    state["divergences"] = int(state.get("divergences") or 0) + 1
    state.setdefault("audited", {})[key_id] = {"status": "divergence", "at": now_iso(now)}
    write_json(Path(sd) / STATE_FILE, state)
    rec = {"at": now_iso(now), "repo": tower_res.get("repo"), "sha": tower_res.get("sha"),
           "cloud_id": cloud_res.get("id"), "tower_id": tower_res.get("id"),
           "tower_outcome": outcome, "tower_reasons": tower_res.get("reasons", [])}
    ledgers.append(sd, "verify-cloud-divergences", rec, now=now)
    trip_breaker(settings, f"audit divergence on {key_id}: Tower {outcome}",
                 mail=mail, now=now)
    return "divergence"


def _green_counts(counts) -> bool:
    """0 failed, 0 errors, some passed. The counts are a peer's own ledger
    text: anything unreadable is simply not green, never an exception."""
    try:
        return int(counts.get("failed", 0)) == 0 and int(counts.get("error", 0)) == 0 \
            and int(counts.get("passed", 0)) > 0
    except (AttributeError, TypeError, ValueError, OverflowError):
        return False


def compare_after_append(settings, ledger, tower_res: dict, *, mail=None) -> str | None:
    """Hook called right after Tower `ledger.append(result)`: compare if a
    matching Linux cloud result exists for the same (repo, sha)."""
    if settings is None or ledger is None:
        return None
    if str(tower_res.get("platform") or "").startswith("linux"):
        return None
    if not getattr(settings, "state_dir", None):
        return None
    repo, sha = tower_res.get("repo"), tower_res.get("sha")
    if not repo or not sha:
        return None
    try:
        folds = verify_ledger._fold(ledger.read())
    except Exception:                                                    # noqa: BLE001
        return None
    peers = set(verify_cloud_lane.cloud_peers(settings))
    for slot in reversed(list(folds.values())):
        res = slot.get("result") or {}
        if res.get("repo") == repo and res.get("sha") == sha \
                and str(res.get("platform") or "").startswith("linux") \
                and (not peers or str(res.get("install") or "") in peers):
            if _green_counts(res.get("counts")):
                return compare(settings, res, tower_res, mail=mail)
    return None
