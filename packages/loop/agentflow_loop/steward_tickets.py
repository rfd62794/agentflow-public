"""Judgment tickets: the steward's one LLM-facing surface (Deterministic_Steward_Core).

The steward does every deterministic duty itself; anything that needs a model
or a human becomes a structured ticket row instead of an LLM call inside the
pass. A ticket carries a question, evidence refs, 1-4 options, a route, an
urgency, a deadline, and a default-if-no-answer that is ALWAYS the
conservative hold (option 0 - emit() inserts it and `default_option` never
moves off it).

The router is a table, not a decision: the emit site names the ticket's kind
and the kind names the handler. review/diff questions route to a headless
subagent, root-cause/drafting to Devin, and the Robert-only classes (deploy,
money, IAM, protected repos, classifier refusals) route to Robert with the
exact command recorded in `command`. An unknown kind routes to Robert - the
safe direction is always "more eyes", never "no eyes".

Storage: one JSON file per ticket under <state_dir>/steward-tickets/, written
tmp + replace like the other state records, plus an append-only
steward-tickets.jsonl event ledger. `emit` dedupes on (kind, repo, ref)
against open/claimed/answered tickets, so a condition that stays broken keeps
one row, not one per pass; a defaulted or applied ticket re-emits fresh the
next time the same condition is seen.

Lifecycle: open -> claimed -> answered -> applied; open|claimed past
deadline -> defaulted (the hold option applied). `apply_pending` is the only
writer of the applied/defaulted tail; the answer is recorded separately by
`answer` so the answering lane never has to run the effect itself.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

DIR_NAME = "steward-tickets"
LEDGER_NAME = "steward-tickets.jsonl"

OPEN_STATUSES = frozenset({"open", "claimed", "answered"})
ROUTES = ("subagent", "devin", "robert")
URGENCY = ("low", "normal", "high")

#: kind -> handler route. A kind not listed routes to Robert: an unknown
#: question class is always a Robert question, never silently a subagent's.
KIND_ROUTES = {
    "merge_conflict": "subagent",        # review/diff: which side wins
    "review_diff": "subagent",
    "root_cause": "devin",
    "drafting": "devin",
    "resync_decision": "devin",
    "stall_finding": "devin",
    "mail_needs_model": "devin",
    "deploy": "robert",
    "money": "robert",
    "iam": "robert",
    "protected_repo": "robert",
    "classifier_refusal": "robert",
    "merge_deferred": "robert",
}

#: how long a ticket waits for its route before the conservative default
#: applies. Robert-only questions wait the longest - they are deliberately
#: human attention, and a short deadline would paper a human gate.
DEADLINE_MINUTES = {"subagent": 120, "devin": 360, "robert": 1440}

HOLD = {"label": "hold - take no action; revisit on a later pass",
        "action": {"type": "hold"}}

MAX_OPTIONS = 4


def route_for(kind: str) -> str:
    return KIND_ROUTES.get(str(kind or "").strip(), "robert")


def _utc(now: datetime | None) -> datetime:
    now = now or datetime.now(timezone.utc)
    return now if now.tzinfo else now.replace(tzinfo=timezone.utc)


def _iso(now: datetime) -> str:
    return _utc(now).isoformat(timespec="seconds")


def _parse(text) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(str(text).strip())
    except (ValueError, TypeError):
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def dir_for(state_dir) -> Path:
    return Path(state_dir) / DIR_NAME


def ticket_key(finding) -> str:
    """The stable dedup key for a stall finding - a pure function of WHICH
    detector fired and on WHAT subject, never of the text's counters,
    durations or timestamps ("skipped 7 passes in a row" and "skipped 8" are
    one stall, so one key). 'stall:dispatch', 'stall:verify:<request id>',
    'stall:queue-push:<repo>'; a finding with no 'detector:' shape falls back
    to a digest of its digit-masked text, so it is still stable per pass."""
    text = " ".join(str(finding or "").split())
    body = text[len("stall:"):].strip() if text.lower().startswith("stall:") else text
    head, sep, rest = body.partition(":")
    head = head.strip().lower()
    detector = _slug(head, 40) if sep and re.fullmatch(r"[a-z][a-z -]{0,39}", head) else ""
    if not detector:
        masked = re.sub(r"\d+", "#", body.lower())
        return "stall:other:" + hashlib.sha256(masked.encode("utf-8")).hexdigest()[:10]
    subject = ""
    if detector == "verify":
        m = re.match(r"\s*request (\S+) open", rest)
        subject = m.group(1) if m else ""
    elif detector == "queue-push":
        m = re.match(r"\s*(\S+) has ", rest)
        subject = m.group(1) if m else ""
    return f"stall:{detector}" + (f":{_slug(subject, 60)}" if subject else "")


def _slug(text: str, limit: int = 48) -> str:
    out = "".join(c if c.isalnum() or c in "-_" else "-"
                  for c in str(text or "")).strip("-")
    while "--" in out:
        out = out.replace("--", "-")
    return (out or "x")[:limit]


def _path(state_dir, ticket_id: str) -> Path:
    return dir_for(state_dir) / f"{_slug(ticket_id, 96)}.json"


def _write(path: Path, rec: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(rec, indent=1, sort_keys=True) + "\n",
                   encoding="utf-8")
    os.replace(tmp, path)


def _load(path: Path) -> dict | None:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _ledger(state_dir, event: str, rec: dict, *, now: datetime) -> None:
    """One append-only line per emit/claim/answer/apply, through the ledger
    registry's stamped envelope (v/ts + scrub) - never fails."""
    from agentflow_loop import ledgers
    ledgers.append(state_dir, LEDGER_NAME[:-len(".jsonl")],
                   {"at": _iso(now), "event": event,
                    "id": rec.get("id"), "kind": rec.get("kind"),
                    "repo": rec.get("repo"), "ref": rec.get("ref")},
                   now=now)


def all_tickets(state_dir) -> list[dict]:
    """Every ticket file, newest first; corrupt files are skipped."""
    out = []
    try:
        files = sorted(dir_for(state_dir).glob("*.json"))
    except OSError:
        return []
    for path in files:
        rec = _load(path)
        if rec is not None:
            out.append(rec)
    out.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
    return out


def open_tickets(state_dir) -> list[dict]:
    return [r for r in all_tickets(state_dir)
            if r.get("status") in OPEN_STATUSES]


def _normalise_options(options) -> list[dict]:
    """[HOLD, *caller options] capped at MAX_OPTIONS; the hold is always
    index 0 so `default_option = 0` can never accidentally act."""
    out = [dict(HOLD, action=dict(HOLD["action"]))]
    for opt in options or ():
        if not isinstance(opt, dict):
            continue
        label = str(opt.get("label") or "").strip()
        action = opt.get("action")
        if not label or not isinstance(action, dict) \
                or not str(action.get("type") or "").strip():
            continue
        out.append({"label": label, "action": dict(action)})
    return out[:MAX_OPTIONS]


def emit(state_dir, kind: str, repo: str, ref: str, question: str, *,
         evidence=(), options=(), urgency: str = "normal", route: str = "",
         command: str = "", deadline_minutes=None, now=None) -> tuple[dict, bool]:
    """File a ticket, or return the existing open one for the same
    (kind, repo, ref). Returns (record, created) - `created` False means the
    condition already had a live ticket: it is updated in place (last_seen,
    seen_count, the latest question/evidence) with NO new ledger line, and
    the caller must not wake anyone for it."""
    now = _utc(now)
    kind = str(kind or "?").strip()
    repo, ref = str(repo or ""), str(ref or "")
    for rec in open_tickets(state_dir):
        if rec.get("kind") == kind and rec.get("repo") == repo \
                and rec.get("ref") == ref:
            return _touch(state_dir, rec, question, evidence, now), False
    route = str(route or "").strip() or route_for(kind)
    if route not in ROUTES:
        route = "robert"
    urgency = str(urgency or "normal").strip()
    if urgency not in URGENCY:
        urgency = "normal"
    try:
        minutes = float(deadline_minutes) if deadline_minutes is not None \
            else DEADLINE_MINUTES[route]
    except (TypeError, ValueError):
        minutes = DEADLINE_MINUTES[route]
    stamp = now.strftime("%Y%m%d-%H%M%S")
    base = f"{stamp}-{kind}-{repo}-{ref}"
    ticket_id = _slug(base, 96)
    n = 1
    while _path(state_dir, ticket_id).exists():
        n += 1
        ticket_id = _slug(base, 88) + f"-{n}"
    rec = {
        "id": ticket_id, "kind": kind, "repo": repo, "ref": ref,
        "question": str(question or "").strip(),
        "evidence": [str(e) for e in (evidence or ())][:12],
        "options": _normalise_options(options),
        "route": route, "urgency": urgency,
        "command": str(command or "").strip(),
        "default_option": 0,
        "deadline_at": _iso(now + timedelta(minutes=minutes)),
        "created_at": _iso(now), "status": "open",
        "last_seen": _iso(now), "seen_count": 1,
        "claimed_by": "", "answer": None,
    }
    _write(_path(state_dir, ticket_id), rec)
    _ledger(state_dir, "emit", rec, now=now)
    return rec, True


def _touch(state_dir, rec: dict, question, evidence, now: datetime) -> dict:
    """Record that an open ticket's condition was seen again: the pass count
    and time, plus the latest question/evidence (counters move, the key does
    not). An answered ticket keeps the question its answerer saw."""
    try:
        rec["seen_count"] = int(rec.get("seen_count") or 1) + 1
    except (TypeError, ValueError):
        rec["seen_count"] = 2
    rec["last_seen"] = _iso(now)
    if rec.get("status") in ("open", "claimed"):
        if str(question or "").strip():
            rec["question"] = str(question).strip()
        if evidence:
            rec["evidence"] = [str(e) for e in evidence][:12]
    try:
        _write(_path(state_dir, rec["id"]), rec)
    except OSError:
        pass
    return rec


def _transition(state_dir, ticket_id, *, want, set_fields, event, now):
    """Load, check status, write back. Returns (rec, "") or (None, why)."""
    now = _utc(now)
    rec = _load(_path(state_dir, ticket_id))
    if rec is None:
        return None, f"no ticket {ticket_id!r}"
    if rec.get("status") not in want:
        return None, f"ticket {ticket_id} is {rec.get('status')}, " \
                     f"expected {'/'.join(sorted(want))}"
    rec.update(set_fields)
    _write(_path(state_dir, ticket_id), rec)
    _ledger(state_dir, event, rec, now=now)
    return rec, ""


def claim(state_dir, ticket_id: str, by: str, *, now=None) -> tuple[dict | None, str]:
    """open -> claimed: somebody is actively answering it."""
    return _transition(state_dir, ticket_id, want={"open"},
                       set_fields={"status": "claimed",
                                   "claimed_by": str(by or "").strip()},
                       event="claim", now=now)


def answer(state_dir, ticket_id: str, option: int, by: str, *,
           note: str = "", now=None) -> tuple[dict | None, str]:
    """open|claimed -> answered: a chosen option, recorded, applied by the
    next pass (or `apply_pending` directly)."""
    now = _utc(now)
    rec = _load(_path(state_dir, ticket_id))
    if rec is None:
        return None, f"no ticket {ticket_id!r}"
    if rec.get("status") not in ("open", "claimed"):
        return None, f"ticket {ticket_id} is {rec.get('status')}, " \
                     "expected open/claimed"
    try:
        idx = int(option)
    except (TypeError, ValueError):
        return None, f"option must be an index 0..{len(rec.get('options') or []) - 1}"
    if idx < 0 or idx >= len(rec.get("options") or []):
        return None, f"option {idx} out of range (0..{len(rec.get('options') or []) - 1})"
    rec["answer"] = {"option": idx, "by": str(by or "").strip(),
                     "note": str(note or "").strip(), "at": _iso(now)}
    rec["status"] = "answered"
    _write(_path(state_dir, ticket_id), rec)
    _ledger(state_dir, "answer", rec, now=now)
    return rec, ""


def apply_pending(state_dir, actions: dict, *, now=None) -> dict:
    """Apply what is ready: answered tickets run their chosen option's
    action; open/claimed tickets past deadline run option[default_option]
    (always the hold). `actions` maps action type -> fn(ticket, option) ->
    (ok, detail); a missing handler or a False return leaves the ticket
    answerable for a later pass and lands in errors.

    Returns {"applied": [...], "defaulted": [...], "errors": [...]}."""
    now = _utc(now)
    out = {"applied": [], "defaulted": [], "errors": []}
    actions = dict(actions or {})
    actions.setdefault("hold", lambda _t, _o: (True, "hold"))
    for rec in all_tickets(state_dir):
        status = rec.get("status")
        deadline = _parse(rec.get("deadline_at"))
        overdue = deadline is not None and now >= deadline
        if status == "answered":
            ans = rec.get("answer") or {}
            idx = ans.get("option")
            options = rec.get("options") or []
            if not isinstance(idx, int) or idx < 0 or idx >= len(options):
                out["errors"].append(f"{rec['id']}: bad answer option {idx!r}")
                continue
            opt = options[idx]
            atype = str(opt.get("action", {}).get("type") or "")
            handler = actions.get(atype)
            if handler is None:
                out["errors"].append(f"{rec['id']}: no handler for action {atype!r}")
                continue
            try:
                ok, detail = handler(rec, opt)
            except Exception as exc:                                 # noqa: BLE001
                ok, detail = False, f"{atype}: {exc}"
            if not ok:
                out["errors"].append(f"{rec['id']}: {detail}")
                continue
            rec["applied"] = {"option": idx, "by": ans.get("by") or "",
                              "detail": str(detail or ""), "at": _iso(now)}
            rec["status"] = "applied"
            _write(_path(state_dir, rec["id"]), rec)
            _ledger(state_dir, "apply", rec, now=now)
            out["applied"].append(f"{rec['id']}: {opt['label']} - {detail}")
        elif status in ("open", "claimed") and overdue:
            idx = int(rec.get("default_option") or 0)
            opt = (rec.get("options") or [HOLD])[idx]
            atype = str(opt.get("action", {}).get("type") or "hold")
            handler = actions.get(atype)
            if handler is None:
                out["errors"].append(
                    f"{rec['id']}: no handler for default action {atype!r}")
                continue
            try:
                ok, detail = handler(rec, opt)
            except Exception as exc:                                 # noqa: BLE001
                ok, detail = False, f"{atype}: {exc}"
            if not ok:
                out["errors"].append(f"{rec['id']}: {detail}")
                continue
            rec["applied"] = {"option": idx, "by": "deadline",
                              "detail": str(detail or ""), "at": _iso(now)}
            rec["status"] = "defaulted"
            _write(_path(state_dir, rec["id"]), rec)
            _ledger(state_dir, "default", rec, now=now)
            out["defaulted"].append(f"{rec['id']}: {opt['label']}")
    return out


def render(tickets) -> str:
    """The `steward tickets` listing: one block per ticket."""
    lines = []
    for rec in tickets:
        head = (f"{rec.get('id')}  [{rec.get('status')}] "
                f"{rec.get('route')}/{rec.get('urgency')} "
                f"{rec.get('kind')} {rec.get('repo')} {rec.get('ref')}".rstrip())
        lines.append(head)
        lines.append(f"  {rec.get('question')}")
        for i, opt in enumerate(rec.get("options") or []):
            default = " (default)" if i == int(rec.get("default_option") or 0) else ""
            lines.append(f"  {i}: {opt.get('label')}{default}")
        if rec.get("command"):
            lines.append(f"  command: {rec['command']}")
        ans = rec.get("answer")
        if isinstance(ans, dict):
            lines.append(f"  answered: option {ans.get('option')} by "
                         f"{ans.get('by')} at {ans.get('at')}"
                         + (f" - {ans.get('note')}" if ans.get("note") else ""))
        app = rec.get("applied")
        if isinstance(app, dict):
            lines.append(f"  applied: option {app.get('option')} at "
                         f"{app.get('at')} - {app.get('detail')}")
        lines.append(f"  deadline: {rec.get('deadline_at')}")
    return "\n".join(lines)
