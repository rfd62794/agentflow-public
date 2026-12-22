"""The verify lane's no-suite skip filters (Verify_Lane_Skip_Merged_And_Backoff).

Two live shapes the lane used to burn a full request timeout on (Home
Tower, 2026-10-13: Device_Profiles, Health_Command_Followups, Scrub_* rows
re-picked every pass):

- already merged: the row's recorded head sha is an ancestor of
  <remote>/<base_branch> - its work landed, by fast-forward or merge commit
  (ancestry covers both). A verdict on a fixed sha cannot change, so the
  lane skips with a log line: no report, no queue write - settling the row
  stays with the existing supersede/mark_done path.
- timed out: a verify killed by the runner timeout left no stored report,
  so the same (repo, branch, sha) was picked again on the next pass. The
  backoff ledger parks the sha for a day; a moved head is a different key
  and is never backed off.
- stale head: a candidate whose recorded sha is not the resolved remote
  tip aborts as stale_ref with no report - and used to be re-picked every
  pass (PhantomArbiter's Boot_Without_Ghost_Imports starved every other
  Review row). The same ledger parks the recorded sha for a day under
  kind "stale_head"; a row update (a different recorded sha) is a
  different key and is never backed off.

Nothing here is a verdict: a skip produces no report and never touches
queue state.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from agentflow_loop import verify_adaptive

BACKOFF_FILE = "verify_lane_backoff.json"
BACKOFF_S = 24 * 60 * 60            # a timed-out sha parks for one day
#: A governor-killed sha parks for one hour (Verify_Suite_Governor): the kill
#: says the machine was too hot to host a suite, so the next pass re-runs at a
#: saner hour instead of the next-day timeout park - and never with the same
#: saturated box it just died on.
RESOURCE_KILL_BACKOFF_S = 60 * 60

# The runner's own timeout marker: verify_setup_env._run appends it to a
# killed suite's output, and verify_failure_evidence.keep lands it in
# rep.tail - the signal the lane consumes, not a new field on the verdict.
_TIMED_OUT = "<timed out>"


def already_merged(seams, repo_root, candidate, remote: str) -> bool:
    """True when `candidate.sha` is already an ancestor of
    `<remote>/<base_branch>` - the row's work is on the merge target and a
    suite run cannot change that. `remote` is the lane's resolved name
    (verify_reports._remote: the canonical remote when one is named, else
    origin); an empty base_branch means "main".

    An optional `seams.pr_state(repo_root, branch) -> str | None` answering
    "MERGED" is the same evidence without the ancestry read; the default
    seams do not carry it (no network by default). A failing git call - any
    code that is not 0 or 1 - answers False: never skip on doubt."""
    pr_state = getattr(seams, "pr_state", None)
    if pr_state is not None and pr_state(repo_root, candidate.branch) == "MERGED":
        return True
    target = f"{remote}/{candidate.base_branch or 'main'}"
    # The target must resolve to a real commit first: an exit 0 from
    # merge-base alone is not proof against a git that answered without
    # actually reading the repo.
    code, out = seams.git(repo_root, "rev-parse", "--verify", "--quiet",
                          f"{target}^{{commit}}")
    if code != 0 or len((out or "").strip()) < 40:
        return False
    code, _ = seams.git(repo_root, "merge-base", "--is-ancestor",
                        candidate.sha, target)
    return code == 0


def timed_out(rep) -> bool:
    """The Report's timeout signal exactly as verify.py records it: the
    runner's `<timed out>` marker line in the suite-output tail."""
    return _TIMED_OUT in (getattr(rep, "tail", None) or [])


def killed(rep) -> bool:
    """Any early-stop marker the runner left: `<timed out>` plus the
    adaptive runner's `<stalled>` / `<projected over limit>` (P1/P2). Each
    is a kill the suite never judged - the park signal, never a defect."""
    return verify_adaptive.kill_marker_strict(
        getattr(rep, "tail", None) or []) is not None


def kill_reason(rep) -> str:
    """Which early stop a killed report names - rep.kill_reason when verify
    set it, else the marker itself (a rep faked without the new field)."""
    return getattr(rep, "kill_reason", "") or \
        verify_adaptive.kill_marker_strict(
            getattr(rep, "tail", None) or []) or ""


# ---- the timeout backoff ledger ------------------------------------------------


def _ledger_path(state_dir) -> Path:
    return Path(state_dir) / BACKOFF_FILE


def _key(repo: str, branch: str, sha: str) -> str:
    return f"{repo}\t{branch}\t{sha}"


def _load(state_dir) -> dict:
    """The ledger as a dict; a missing, corrupt or non-object file reads as
    empty - a partially written file must never wedge the lane."""
    try:
        data = json.loads(_ledger_path(state_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(state_dir, data: dict) -> None:
    """tmp-then-replace, so a crash mid-write cannot leave a torn file the
    next pass has to read."""
    path = _ledger_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def record_timeout(state_dir, repo: str, branch: str, sha: str, now,
                   *, reason: str = "timeout", tier: str = "") -> None:
    """Park (repo, branch, sha) for BACKOFF_S after a kill: one durable
    record - `kind` "inconclusive" plus which stop (`reason`) and which
    `tier` ran - so the next pass skips the sha and a later reader can say
    why it parked. An unwritable ledger is not worth losing a verify pass
    over - the next pass simply re-times out."""
    try:
        data = _load(state_dir)
        data[_key(repo, branch, sha)] = {
            "kind": "inconclusive", "reason": reason or "timeout",
            "tier": tier or "", "at": float(now)}
        _save(state_dir, data)
    except OSError:
        pass


def clear_timeout(state_dir, repo: str, branch: str, sha: str) -> None:
    """Any non-kill outcome clears the key - a parked sha that ran to
    completion once never stays parked. A stale_head record at the key is a
    different signal: only the kill timestamp it carries clears, the park
    stands. A resource_kill entry clears the same way: the suite ran again
    after the governor's hold."""
    try:
        data = _load(state_dir)
        key = _key(repo, branch, sha)
        entry = data.get(key)
        if isinstance(entry, dict):
            if entry.get("kind") in ("inconclusive", "resource_kill"):
                del data[key]
                _save(state_dir, data)
            elif "timeout_at" in entry:
                del entry["timeout_at"]
                _save(state_dir, data)
        elif entry is not None:
            del data[key]
            _save(state_dir, data)
    except OSError:
        pass


def backoff_left(state_dir, repo: str, branch: str, sha: str, now,
                 window_s: float = BACKOFF_S) -> float:
    """Seconds of kill backoff left for (repo, branch, sha); 0 when the
    key is absent, expired, or the recorded value is not a timestamp. A
    moved head is a different sha - a different key - never backed off. A
    stale_head record keeps the park it displaced under "timeout_at"; an
    "inconclusive" entry carries its own "at"."""
    entry = _load(state_dir).get(_key(repo, branch, sha))
    if isinstance(entry, dict):
        # a stale_head parks the kill it displaced under "timeout_at"; an
        # "inconclusive" entry carries the kill's own "at"
        ts = entry.get("timeout_at")
        if ts is None:
            ts = entry.get("at") if entry.get("kind") == "inconclusive" else None
    else:
        ts = entry
    if not isinstance(ts, (int, float)) or isinstance(ts, bool):
        return 0.0
    return max(0.0, float(ts) + window_s - float(now))


def backed_off(state_dir, repo: str, branch: str, sha: str, now,
               window_s: float = BACKOFF_S) -> bool:
    return backoff_left(state_dir, repo, branch, sha, now, window_s) > 0


def park_reason(state_dir, repo: str, branch: str, sha: str) -> str:
    """The kill reason a parked record names ("timeout" / "stalled" /
    "projected_over_limit"); "timeout" for a legacy float entry, a
    stale-carried park, or anything without a recorded reason - the log
    line always has a word to say."""
    entry = _load(state_dir).get(_key(repo, branch, sha))
    if isinstance(entry, dict) and entry.get("kind") == "inconclusive":
        return str(entry.get("reason") or "timeout")
    return "timeout"


def record_stale_head(state_dir, repo: str, branch: str, recorded_sha,
                      resolved_sha, now) -> None:
    """Park (repo, branch, recorded_sha) for BACKOFF_S after a stale_ref
    abort: the row's recorded head is not the resolved remote tip, the run
    saved no report, and without the entry the same row wins the one slot
    on every pass. `recorded_sha` is the ROW's sha (pick.sha) - a row that
    recorded a new head is a different key and is never backed off.
    `resolved_sha` is the tip verify saw (rep.head) or None when the
    refusal path left it unset. A live timeout park at the key is carried
    along under "timeout_at", not cleared."""
    try:
        data = _load(state_dir)
        key = _key(repo, branch, recorded_sha)
        old = data.get(key)
        if isinstance(old, dict):
            # a carried timeout, or a standing inconclusive park's own "at"
            old = old.get("timeout_at") if "timeout_at" in old \
                else old.get("at") if old.get("kind") == "inconclusive" \
                else None
        entry = {"kind": "stale_head", "resolved_sha": resolved_sha,
                 "at": float(now)}
        if isinstance(old, (int, float)) and not isinstance(old, bool):
            entry["timeout_at"] = float(old)
        data[key] = entry
        _save(state_dir, data)
    except OSError:
        pass


def stale_head(state_dir, repo: str, branch: str, recorded_sha) -> dict | None:
    """The stale_head entry at the key, or None - a bare float is a timeout
    park (entries written before `kind` existed read as "timeout")."""
    entry = _load(state_dir).get(_key(repo, branch, recorded_sha))
    if isinstance(entry, dict) and entry.get("kind", "timeout") == "stale_head":
        return entry
    return None


def stale_backoff_left(state_dir, repo: str, branch: str, recorded_sha, now,
                       window_s: float = BACKOFF_S) -> float:
    """Seconds of stale-head backoff left for (repo, branch, recorded_sha);
    0 when the key is absent, expired, a timeout entry, or its timestamp is
    unreadable."""
    entry = stale_head(state_dir, repo, branch, recorded_sha)
    at = (entry or {}).get("at")
    if not isinstance(at, (int, float)) or isinstance(at, bool):
        return 0.0
    return max(0.0, float(at) + window_s - float(now))


def stale_backed_off(state_dir, repo: str, branch: str, recorded_sha, now,
                     window_s: float = BACKOFF_S) -> bool:
    return stale_backoff_left(state_dir, repo, branch, recorded_sha, now,
                              window_s) > 0


# ---- the resource-kill park (Verify_Suite_Governor) ----------------------------


def record_resource_kill(state_dir, repo: str, branch: str, sha: str,
                         now) -> None:
    """Park (repo, branch, sha) for RESOURCE_KILL_BACKOFF_S under kind
    "resource_kill". The governor killed the suite under machine pressure -
    a non-verdict like the timeout park, but the box is hot right now, so the
    hold is shorter and lands under its own kind: a live timeout park at the
    key is carried along under "timeout_at", exactly as record_stale_head
    does."""
    try:
        data = _load(state_dir)
        key = _key(repo, branch, sha)
        old = data.get(key)
        if isinstance(old, dict):
            old = old.get("timeout_at")
        entry = {"kind": "resource_kill", "at": float(now)}
        if isinstance(old, (int, float)) and not isinstance(old, bool):
            entry["timeout_at"] = float(old)
        data[key] = entry
        _save(state_dir, data)
    except OSError:
        pass


def resource_kill_backoff_left(state_dir, repo: str, branch: str, sha: str,
                               now,
                               window_s: float = RESOURCE_KILL_BACKOFF_S) -> float:
    """Seconds of resource-kill backoff left for (repo, branch, sha); 0 when
    the key is absent, expired, a timeout/stale_head entry, or its timestamp
    is unreadable. A moved head is a different sha - never backed off."""
    entry = _load(state_dir).get(_key(repo, branch, sha))
    if not isinstance(entry, dict) or entry.get("kind") != "resource_kill":
        return 0.0
    at = entry.get("at")
    if not isinstance(at, (int, float)) or isinstance(at, bool):
        return 0.0
    return max(0.0, float(at) + window_s - float(now))


def skipped_note(s: dict) -> str:
    """The per-kind skip counts the lane's pass summary carries once at least
    one candidate was parked - "; skipped K (merged a, timeout-backoff b,
    stale-head c, ...)"; an empty tally adds nothing to the line."""
    n = sum(s.values())
    detail = (f"merged {s['merged']}, timeout-backoff {s['timeout']}, "
              f"stale-head {s['stale']}")
    for k, label in (("harness", "harness-held"), ("resource_kill",
                     "resource-kill"), ("capacity", "capacity")):
        if s[k]:
            detail += f", {label} {s[k]}"
    return f"; skipped {n} ({detail})" if n else ""
