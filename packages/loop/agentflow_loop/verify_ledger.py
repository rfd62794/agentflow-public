"""The shared verify-request ledger's records and its compare-and-set Ledger
(docs/VERIFY.md): JSONL on the mailbox relay branch, one first-wins fold per
request id. Split out of verify_lane.py to keep that module under the file-size
ratchet; verify_lane re-exports every name here, so callers and tests keep
using `verify_lane.Ledger`, `verify_lane.open_requests`, and so on."""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone

from agentflow_loop import mailbox_relay

# The shared ledger on the mailbox relay branch; `_fold` gives each request id
# its first record of every kind.
REQUESTS_PATH = "verify/requests.jsonl"
REQUEST_KINDS = ("request", "claim", "result", "unclaimed", "requeued")
# An unmeasured full suite's footprint. The largest measured laptop verify peak
# was 2.55 GB across 114 runs; the install floor is still compared separately through max().
DEFAULT_MIN_RAM_GB = 3.0
SCOPED_MIN_RAM_GB = 2.0                       # an unmeasured targeted/docs footprint
TIERS = ("full", "targeted", "docs", "skip", "test-only", "scaffold",
         "patch", "feature")                  # a request's tier (or change
                                              # class); absent reads "full"
TIER_MODES = ("auto", "docs", "targeted", "force-full")  # how the router reads
                                              # `tier`; absent = a legacy record
PRIORITIES = ("normal", "urgent")             # a request's priority; absent reads "normal"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _age_s(at: str, now: datetime | None = None) -> float:
    """Seconds since an iso timestamp; inf when unparsable (a broken record expires)."""
    try:
        then = datetime.fromisoformat(str(at))
    except ValueError:
        return float("inf")
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    return max(0.0, ((now or datetime.now(timezone.utc)) - then).total_seconds())


def _fold(records) -> dict[str, dict]:
    """request id -> {"request", "claim"?, "result"?, "unclaimed"?,
    "requeued"?}; first wins."""
    state: dict[str, dict] = {}
    for rec in records:
        rid, kind = rec.get("id"), rec.get("type")
        if rid and kind in REQUEST_KINDS:
            state.setdefault(rid, {}).setdefault(kind, rec)
    return state


def _claimable(slot: dict | None) -> bool:
    """A request nobody has claimed, answered, expired or requeued yet."""
    return bool(slot) and "request" in slot and not any(
        kind in slot for kind in ("claim", "result", "unclaimed", "requeued"))


def _claimed_unanswered(slot: dict | None) -> bool:
    """A claim still standing: claimed, but no result, expiry or requeue
    close yet - the cloud-orphan CAS gate (first-wins keeps a late cloud
    result the only answer that counts)."""
    return bool(slot) and "claim" in slot and not any(
        kind in slot for kind in ("result", "unclaimed", "requeued"))


def open_requests(records) -> list[dict]:
    """Still-open request records: `urgent` first, then oldest `requested_at`
    inside each rank (a stable sort - priority reorders, never skips)."""
    return sorted((slot["request"] for slot in _fold(records).values()
                   if _claimable(slot)),
                  key=lambda r: (0 if str(r.get("priority") or "") == "urgent"
                                 else 1, str(r.get("requested_at") or "")))


def suite_footprint_gb(records, repo: str, tier: str = "full", *,
                       install: str | None = None) -> float | None:
    """The newest measured `used_ram_gb` for (repo, tier), or None if never
    measured. A result record without `tier` reads as `full`, so an old full
    run's footprint never sizes a scoped request or the reverse. `install`
    filters the measurement to that install's own result records - a peer's
    bigger machine never sizes this install's lane (2026-10-10: the laptop
    deferred AgentFlow/full on the Tower's 24-worker 6 GB while its own suite
    peaks at 1.8 GB). Records written before installs were recorded carry no
    `install`, so they match only an unfiltered (install=None) read."""
    for rec in reversed(records):
        if rec.get("type") == "result" and rec.get("repo") == repo \
                and (rec.get("tier") or "full") == tier and rec.get("used_ram_gb") \
                and rec.get("install") == install:
            return float(rec["used_ram_gb"])
    return None


def tier_floor_gb(tier: str) -> float:
    """The unmeasured footprint for a tier: scoped runs get a smaller floor
    than the full suite so they are not starved by its measured trough."""
    return DEFAULT_MIN_RAM_GB if tier == "full" else SCOPED_MIN_RAM_GB


def footprint_need_gb(measured, tier: str) -> float:
    """The free GB a suite needs. Full: max(3 GB default, measured) - proof can
    raise the need, never lower it below the default. Other tiers: the measured
    footprint, else the scoped default."""
    if tier == "full":
        return max(DEFAULT_MIN_RAM_GB, float(measured or 0))
    return float(measured) if measured else SCOPED_MIN_RAM_GB


class Ledger:
    """`verify/requests.jsonl` on the mailbox relay branch (mailbox_relay.Branch),
    shared by every install that can reach the remote. `branch` is seam-shaped:
    tests fake the whole Ledger, never a Branch."""

    def __init__(self, branch):
        self.branch = branch

    def read(self) -> list[dict]:
        return self.branch.lines(REQUESTS_PATH)

    def append(self, rec: dict, message: str = "") -> None:
        self.branch.append(REQUESTS_PATH, [rec],
                           message or f"verify: {rec.get('type', '?')} {rec.get('id', '')}")

    def _guarded(self, recs, pred, message: str) -> bool:
        """Commit `recs` (a list of records, appended in order) iff
        `pred(records)` still holds at push time. The remote ref's
        non-fast-forward refusal is the CAS: a loser re-reads and re-checks
        the predicate against the winner's line, so a lost race returns False."""
        branch = self.branch
        payload = "".join(json.dumps(r, sort_keys=True) + "\n" for r in recs)
        for _ in range(mailbox_relay.RETRIES):
            tip = branch.fetch()
            body = branch.read(REQUESTS_PATH, tip)
            if body and not body.endswith("\n"):
                body += "\n"
            if not pred(mailbox_relay.parse(body)):
                return False
            sha = branch._commit(
                tip, {REQUESTS_PATH: body + payload}, message)
            code, _ = branch.git(branch.repo, "push", "-q", branch.remote,
                                 f"{sha}:refs/heads/{branch.branch}")
            if code == 0:
                return True
            time.sleep(1)
        raise mailbox_relay.RelayError(
            f"verify ledger: could not push after {mailbox_relay.RETRIES} tries")

    def claim(self, req_id: str, install: str) -> bool:
        """True when this install's claim landed; False when the request is
        already claimed, answered or expired - the directive's atomic gate."""
        rec = {"type": "claim", "id": req_id, "install": install, "at": _now()}
        return self._guarded([rec],
                             lambda rs: _claimable(_fold(rs).get(req_id)),
                             f"verify: {install} claims {req_id}")

    def mark_unclaimed(self, req_id: str, install: str) -> bool:
        """The expiry marker; whoever writes it owns the unclaimed mail."""
        rec = {"type": "unclaimed", "id": req_id, "install": install, "at": _now()}
        return self._guarded([rec],
                             lambda rs: _claimable(_fold(rs).get(req_id)),
                             f"verify: {req_id} timed out unclaimed")

    def mark_requeued(self, req_id: str, install: str, new_rec: dict) -> bool:
        """Close `req_id` as requeued AND append its replacement `new_rec` in
        ONE guarded commit: the expired original can never stay claimable
        beside its copy (the a.3 requeue used to leave it open forever -
        unbounded ledger growth and phantom concurrent suites). The CAS is
        the same _claimable gate claim/mark_unclaimed use: a request claimed
        or already closed since the read is left alone and False returns."""
        close = {"type": "requeued", "id": req_id, "install": install,
                 "requeued_as": new_rec.get("id"), "at": _now()}
        return self._guarded(
            [close, new_rec],
            lambda rs: _claimable(_fold(rs).get(req_id)),
            f"verify: {install} requeues {req_id} as {new_rec.get('id')}")

    def close_claimed(self, req_id: str, install: str, result: dict,
                      new_rec: dict | None = None) -> bool:
        """Close a still-unanswered CLAIM with `result` (the cloud-orphan
        `cloud-lost`), optionally filing its replacement request `new_rec`
        in the same guarded commit - so the pair lands together or not at
        all. The CAS requires the claim to still be open: a late cloud
        result or another install's close lands first and this returns
        False with nothing committed."""
        recs = [result] + ([new_rec] if new_rec else [])
        return self._guarded(
            recs,
            lambda rs: _claimed_unanswered(_fold(rs).get(req_id)),
            f"verify: {install} closes {req_id} unanswered"
            + (f", requeues as {new_rec.get('id')}" if new_rec else ""))


def request(ledger, repo: str, ref: str, *, requester: str, pr: int | None = None,
            base: str = "main", now: str | None = None, tier: str = "full",
            min_free_ram_gb: float | None = None, priority: str | None = None,
            origin_at: str | None = None,
            cloud_ok: bool = False, settings=None,
            files=None, diff: str | None = None, repo_root=None,
            git=None, auto_stamp: bool = True,
            tier_mode: str | None = None) -> dict:
    """Write one request record; `ref` is `<branch>@<sha>` and the sha is the pin
    the lane refuses to run past. `tier` is a floor: the lane recomputes
    eligibility from the diff itself and runs it only when it meets that floor,
    else full. `tier_mode` (TIER_MODES) is how a repo in `[verify.router] mode
    = "auto"` reads the request: `auto` (the default for a `full` stamp) runs
    the tier the classifier earns, `force-full` runs full, `docs`/`targeted`
    keep the floor rule. It is written BESIDE `tier`, which stays `full` for an
    `auto` request so a lane without the router behaves exactly as before. `priority` is the queue rank (`urgent` is served first); `origin_at`
    is the ORIGINAL filing time a requeue copies forward so the request TTL can
    never be reset - a fresh request's origin is simply its own requested_at.
    `cloud_ok` marks the request servable by a [verify.cloud] linux peer;
    `auto_stamp=False` keeps `[verify.cloud] auto` from adding that mark.
    Returns the record - the CLI prints its `id`."""
    repo = str(repo).strip()
    branch, _, sha = str(ref).rpartition("@")
    if not re.fullmatch(r"[\w.-]+", repo):
        raise ValueError(f"repo must be a workspace folder name; got {repo!r}")
    if not branch or not sha:
        raise ValueError(f"expected <branch>@<sha>; got {ref!r}")
    # The sha is the run's pin: the lane prefix-matches it against the resolved
    # tip, so a too-short or non-hex pin would match (almost) anything. 7 is
    # git's own abbreviation floor; 40 covers SHA-1 (SHA-256 repos stay valid
    # hex too, just longer - the lane's startswith compare handles either).
    if not re.fullmatch(r"[0-9a-fA-F]{7,64}", sha):
        raise ValueError(f"sha must be a 7-64 char hex pin; got {sha!r}")
    if tier not in TIERS:
        raise ValueError(f"tier must be one of {TIERS}; got {tier!r}")
    if tier_mode is None:
        tier_mode = tier if tier in ("docs", "targeted") else "auto"
    if tier_mode not in TIER_MODES:
        raise ValueError(f"tier_mode must be one of {TIER_MODES}; got {tier_mode!r}")
    if priority is not None and priority not in PRIORITIES:
        raise ValueError(f"priority must be one of {PRIORITIES}; got {priority!r}")
    if cloud_ok:
        # --cloud-ok marks the request servable by a [verify.cloud] linux
        # peer; the filer's own allowlist is the gate. Without the flag the
        # record below is byte-identical to before this key existed.
        if settings is None:
            from agentflow_loop import config
            settings = config.load()
        from agentflow_loop import verify_cloud_lane
        verify_cloud_lane.check_cloud_ok(repo, settings)
    elif auto_stamp:
        if settings is None:
            try:
                from agentflow_loop import config
                settings = config.load()
            except Exception:                                        # noqa: BLE001
                settings = None
        if settings is not None:
            from agentflow_loop import verify_cloud_evidence
            if verify_cloud_evidence.auto_stamp_eligible(
                    settings, repo, branch, sha, base=base, tier=tier,
                    files=files, diff=diff, repo_root=repo_root, git=git):
                cloud_ok = True
    from directive_queue_mcp import ids
    rec = {"type": "request", "id": f"vr-{ids.new_id().lower()}",
           "repo": repo, "branch": branch, "sha": sha,
           "requester": str(requester or "unknown"),
           "requested_at": now or _now(),
           "origin_at": origin_at or now or _now(),
           # An explicit --min-free-ram stamp wins; else the footprint the lane
           # will measure-fit: max(the unmeasured tier floor, the last
           # measured (repo, tier) footprint).
           "min_free_ram_gb": (float(min_free_ram_gb) if min_free_ram_gb
                              is not None else
                              footprint_need_gb(
                                  suite_footprint_gb(ledger.read(), repo, tier),
                                  tier)),
           "base": base or "main", "tier": tier, "tier_mode": tier_mode}
    if pr:
        rec["pr"] = int(pr)
    if priority:
        rec["priority"] = priority
    if cloud_ok:
        rec["cloud_ok"] = True
    ledger.append(rec, f"verify: request {repo} {branch}@{sha[:12]}")
    return rec
