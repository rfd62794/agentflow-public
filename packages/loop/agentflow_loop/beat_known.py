"""The beat's known-answer judgments (Beat_Executes_Known_Decisions_Directive).

beat() emits needs_judgment[] - the list a controller checks before waking a
model - and three of its kinds carry an answer the harness already knows.
Each lands here behind its own [beat] flag (default off) with a
`<flag>_dry_run` sibling (default true): a dry-run item only logs
`beat known would <action>: <ref> (<reason>)` through the tick's _log and
returns the judgment untouched.

- ``known_apply_refusals`` - a ``dead_run_blocked`` judgment whose reason is
  ``<action> could not land: <error>``, where the error is one of the queue's
  own deliberate refusals (the once-per-hour requeue cooldown, a spent
  requeue cap, no sibling install to reroute to, the once-only auto-retry
  edge already spent), gets one audit record through
  death_classifier.record_death and drops off the list. The edge said
  "not yet" or "no" and a model can only agree - the row stays wherever the
  refused write left it; nothing here requeues. A ``block_human`` judgment
  (its reason is the policy's note, never an error) and an unmapped error
  always pass through.

- ``known_review_verify`` - a ``review_no_evidence`` judgment on a row that
  has a branch and a recorded Head commit writes one
  ``verify_ledger.request("<branch>@<sha>", requester="agentflow-beat")`` -
  the verify lane's own remedy for "never verified"; the lane recomputes
  tier and eligibility itself. At most once per ``<branch>@<sha>`` per hour.

- ``known_review_send_back`` - a ``review_failed`` judgment goes back through
  ``review_step._send_back`` - the tick's own Review -> Blocked -> Queued ->
  Approved walk under the once-only AUTO_RETRY_MARKER - with a canned
  NEEDS_CHANGES verdict built from the reason. A refused send-back (the
  marker already in the log, i.e. the second failure) leaves the row
  Blocked and keeps the judgment. At most once per directive per hour.

A judgment naming a protected repo (directive_queue_mcp's PROTECTED_REPOS)
always passes through unchanged, whatever the flags say. The throttle
records live in <state_dir>/beat-known.json - one small file, written only
when a known action engaged. Nothing here requeues, changes a policy,
retries a refused write, or touches the classifier's table.

SRP split (queue_bookkeeping.py's shape): reading a Judgment into its known
action is pure; every effect - the log line, the death record, the verify
request, the send-back, the state reads - goes through the seams namespace
the caller passes in; default_seams(settings) wires the real ones.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import death_classifier

#: The three independent on/off switches under [beat]; each has a
#: ``<flag>_dry_run`` sibling that defaults true.
FLAGS = ("known_apply_refusals", "known_review_verify", "known_review_send_back")

#: The throttle file under the install state dir:
#: {"verify": {"<repo> <branch>@<sha>": iso}, "send_back": {"<repo>/<file>": iso}}
STATE_FILE = "beat-known.json"
THROTTLE_S = 3600.0

#: The name a beat-written verify request carries - "the action is the tick's
#: own remedy" (verify_lane keeps the requester as a literal label).
REQUESTER = "agentflow-beat"

_COULD_NOT_LAND = " could not land: "
_NO_HEAD_REASON = "in Review with no recorded Head commit"
_NO_EVIDENCE_PREFIX = "no evidence record for head "
_NO_EVIDENCE_SUFFIX = " - never verified"

#: The deliberate refusals the queue's own edges raise - the only errors a
#: "<action> could not land: <error>" judgment may resolve on its own. Each
#: entry names the refusal the canned audit record cites. Order is matching
#: order; every match is a queue write that said "not yet" or "no" on purpose.
_KNOWN_REFUSALS: tuple[tuple[str, re.Pattern, str], ...] = (
    ("requeue_cooldown",
     # queue_block._delegate_requeue_check's window
     re.compile(r"requeued already at .*once per directive per hour"),
     "the once-per-directive-per-hour requeue cooldown"),
    ("requeue_cap_spent",
     # beat._apply / headless_death._apply_death_action's cap note
     re.compile(r"requeue cap \d+ spent"),
     "the death classifier's per-directive requeue cap, spent"),
    ("auto_retry_spent",
     # queue_block.check_transition's refusal once the once-only marker is spent
     re.compile(r"(?:Blocked -> Queued|Queued -> Approved) is Robert's call; "
                r"actor 'agentflow-tick'"),
     "the tick's once-only auto-retry edge, already spent"),
    ("no_sibling_install",
     # beat._apply / headless_death's reroute_install outcome
     re.compile(r"no sibling install to reroute to"),
     "no sibling install to reroute to"),
)


def apply(settings, judgments, *, seams=None, now=None) -> tuple[list, list]:
    """The beat's one seam on needs_judgment[]: returns (judgments left over,
    actions rows). All three flags off -> the list comes back unchanged and
    no seam is touched."""
    cfg = getattr(settings, "beat", None) or {}
    if not isinstance(cfg, dict) or not any(cfg.get(flag) for flag in FLAGS):
        return list(judgments), []
    seams = seams if seams is not None else default_seams(settings)
    now = now or datetime.now()
    protected = _protected()
    state, marks = _load(settings), []
    leftover, actions = [], []
    for j in judgments:
        repo = str(getattr(j, "ref", "") or "").partition("/")[0]
        if repo in protected:
            leftover.append(j)
            continue
        act = _step(j, cfg, seams, state, marks, now)
        if act is None:
            leftover.append(j)
        else:
            actions.append(act)
    if marks:
        try:
            _save(settings, state, now)
        except Exception as exc:                                        # noqa: BLE001
            seams.log(f"beat known: throttle record write failed: {exc}")
    return leftover, actions


def default_seams(settings) -> SimpleNamespace:
    """The real effects, one per action kind - the queue's own calls, not a
    reimplementation of them. The beat passes nothing and gets these; tests
    inject a fake namespace and assert on it."""
    from agentflow_loop import (deps, headless, review_step, tick,
                                verify_lane, verify_ledger)
    from directive_queue_mcp import service, store

    def read_state(repo: str, file: str):
        info = service._find(repo, file)
        return store.read_state(info.path) if info is not None else None

    def record_death(repo: str, file: str, signature, policy, extra=None) -> None:
        death_classifier.record_death(headless._death_dir() / "death_events.jsonl",
                                      repo=repo, directive=file,
                                      signature=signature, policy=policy, extra=extra)

    def verify_request(ledger, repo: str, ref: str, base: str = "main"):
        return verify_ledger.request(ledger, repo, ref,
                                     requester=REQUESTER, base=base)

    def send_back(repo: str, file: str, verdict: dict) -> None:
        pending = review_step.Pending(
            candidate=verify_lane.Candidate(repo, file, Path(file),
                                            "", "main", "", "unresolved"),
            report={})
        review_step._send_back(settings, deps.default(settings, None),
                               pending, verdict)

    return SimpleNamespace(
        log=lambda line: tick._log(settings, line),
        read_state=read_state,
        record_death=record_death,
        ledger=lambda: verify_lane.default_ledger(settings),
        verify_request=verify_request,
        send_back=send_back,
    )


# --- the three known answers --------------------------------------------------


def _step(j, cfg: dict, seams, state: dict, marks: list, now) -> dict | None:
    """One judgment -> an actions row when its known answer applied, else
    None (passes through to the model unchanged)."""
    kind = str(getattr(j, "kind", "") or "")
    if kind == "dead_run_blocked" and cfg.get("known_apply_refusals"):
        return _apply_refusal(j, cfg, seams)
    if kind == "review_no_evidence" and cfg.get("known_review_verify"):
        return _verify(j, cfg, seams, state, marks, now)
    if kind == "review_failed" and cfg.get("known_review_send_back"):
        return _send_back(j, cfg, seams, state, marks, now)
    return None


def _apply_refusal(j, cfg: dict, seams) -> dict | None:
    """'<action> could not land: <error>' where the error is one of the
    queue's deliberate refusals -> one death-events audit record, judgment
    dropped. The row stays wherever the refused write left it."""
    action, sep, error = str(j.reason).partition(_COULD_NOT_LAND)
    if not sep:
        return None                            # a block_human note, not an error
    refusal = _refusal(error)
    if refusal is None:
        return None                            # an unmapped error still needs a model
    if cfg.get("known_apply_refusals_dry_run", True):
        seams.log(f"beat known would record apply refusal: {j.ref} ({j.reason})")
        return None
    repo, _, file = str(j.ref).partition("/")
    key, desc = refusal
    sig = death_classifier.Signature(f"beat_known_{key}", re.compile("$^"))
    pol = death_classifier.Policy(
        "noted",
        note_template=f"beat known: {action} could not land - {desc}; "
                      "the queue's refusal stands, recorded not escalated")
    try:
        seams.record_death(repo, file, sig, pol, {"apply_error": error[:400]})
    except Exception as exc:                                                # noqa: BLE001
        seams.log(f"beat known: refusal record for {j.ref} failed: {str(exc)[:160]}")
        return None
    return {"ref": j.ref, "signature": sig.name, "action": "noted",
            "outcome": f"audit only: {desc}"}


def _verify(j, cfg: dict, seams, state: dict, marks: list, now) -> dict | None:
    """A never-verified Review row gets the verify lane's own remedy: one
    ledger request pinned to <branch>@<sha>, at most once per hour."""
    reason = str(j.reason)
    if not (reason == _NO_HEAD_REASON
            or (reason.startswith(_NO_EVIDENCE_PREFIX)
                and reason.endswith(_NO_EVIDENCE_SUFFIX))):
        return None
    repo, _, file = str(j.ref).partition("/")
    row = seams.read_state(repo, file)
    branch = str(getattr(row, "branch", "") or "").strip()
    head = str(getattr(row, "head_commit", "") or "").strip()
    if not branch or not head:
        return None                            # nothing to pin a request to
    key = f"{repo} {branch}@{head}"
    if _recent(state, "verify", key, now):
        return None                            # requested within the hour already
    if cfg.get("known_review_verify_dry_run", True):
        seams.log(f"beat known would request verify: {j.ref} ({j.reason})")
        return None
    ledger = seams.ledger()
    if ledger is None:
        return None                            # no relay - nothing can ask the lane
    base = str(getattr(row, "base_branch", "") or "") or "main"
    try:
        req = seams.verify_request(ledger, repo, f"{branch}@{head}", base=base)
    except Exception as exc:                                                # noqa: BLE001
        seams.log(f"beat known: verify request for {j.ref} failed: {str(exc)[:160]}")
        return None
    if req is None:
        return None
    _mark(state, marks, "verify", key, now)
    return {"ref": j.ref, "kind": "review_no_evidence",
            "action": "verify_requested", "target": f"{branch}@{head}",
            "verify_id": str(getattr(req, "id", "") or "")}


def _send_back(j, cfg: dict, seams, state: dict, marks: list, now) -> dict | None:
    """review_failed -> the tick's own review send-back (Review -> Blocked ->
    Queued -> Approved under the once-only marker). The row's post-call
    status is the verdict: Queued/Approved drops the judgment; anything else -
    including Blocked, the marker-spent second failure - keeps it."""
    repo, _, file = str(j.ref).partition("/")
    key = f"{repo}/{file}"
    if _recent(state, "send_back", key, now):
        return None                            # sent back within the hour already
    row = seams.read_state(repo, file)
    if row is None or str(getattr(row, "status", "") or "") != "Review":
        return None                            # the row moved; nothing to send back
    if cfg.get("known_review_send_back_dry_run", True):
        seams.log(f"beat known would send back: {j.ref} ({j.reason})")
        return None
    verdict = {"verdict": "NEEDS_CHANGES", "removed_tests": [],
               "findings": [{"file": file, "line": None,
                             "scenario": str(j.reason)}]}
    try:
        seams.send_back(repo, file, verdict)
    except Exception as exc:                                                # noqa: BLE001
        seams.log(f"beat known: send-back for {j.ref} failed: {str(exc)[:160]}")
        return None
    post = seams.read_state(repo, file)
    status = str(getattr(post, "status", "") or "")
    if status in ("Queued", "Approved"):
        _mark(state, marks, "send_back", key, now)
        return {"ref": j.ref, "kind": "review_failed", "action": "sent_back",
                "status": status}
    if post is not None and status == "Blocked":
        # Review -> Blocked landed before the spent marker refused Queued:
        # the send-back ran, so the hour's record is real - and the judgment
        # stays for a model (a second failure is not a known answer).
        _mark(state, marks, "send_back", key, now)
    return None


# --- the refusal table and the throttle file ------------------------------------


def _refusal(error: str) -> tuple[str, str] | None:
    """(key, description) of the known refusal inside the error, else None."""
    for key, pattern, desc in _KNOWN_REFUSALS:
        if pattern.search(error):
            return key, desc
    return None


def _protected() -> frozenset:
    from directive_queue_mcp import config as queue_config
    return frozenset(queue_config.PROTECTED_REPOS)


def _state_path(settings) -> Path:
    return Path(settings.state_dir) / STATE_FILE


def _load(settings) -> dict:
    try:
        data = json.loads(_state_path(settings).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(settings, state: dict, now) -> None:
    """The throttle file, written only when a known action engaged; entries
    older than a day prune on the way out."""
    cutoff = (now - timedelta(hours=24)).isoformat()
    slim = {sec: {k: v for k, v in tab.items() if str(v) >= cutoff}
            for sec, tab in state.items() if isinstance(tab, dict)}
    path = _state_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(slim), encoding="utf-8")
    os.replace(tmp, path)


def _recent(state: dict, section: str, key: str, now) -> bool:
    try:
        then = datetime.fromisoformat(str(state.get(section, {}).get(key, "")))
    except ValueError:
        return False
    return (now - then).total_seconds() < THROTTLE_S


def _mark(state: dict, marks: list, section: str, key: str, now) -> None:
    state.setdefault(section, {})[key] = now.isoformat(timespec="seconds")
    marks.append(key)
