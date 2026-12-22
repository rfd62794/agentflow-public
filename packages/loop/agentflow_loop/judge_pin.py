"""Pinned calibration sets: the same 30 items, before and after.

`--pin-items PATH` (default <state_dir>/evals/judge_pinned.json, outside the
repo) is the comparison key: when PATH does not exist the usual selection
runs and the file is written {"created","limit","items":[{id, repo,
directive, started, label, sendback_reason, reason_class}]}; when it exists
it is LOADED and exactly those ids are judged - an id that no longer
resolves is reported `missing`, never replaced.

`sendback_reason` is the note of the first transition out of `Review` after
the attempt (Blocked, Queued, Approved or a re-dispatch's In progress),
truncated to NOTE_CHARS, classified into a coarse `reason_class` by the
keyword table below. The report prints the class histogram for send-back
rows and kappa twice: on all rows, and on the "judgement" subset that
excludes `harness` rows - labels no reviewer could predict. The subset
figure is informational; the acceptance number stays the all-rows kappa.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from pathlib import Path

FILE_NAME = "judge_pinned.json"
NOTE_CHARS = 200
REASON_CLASSES = ("verify", "scope", "process", "harness", "unknown")

# The review step's send-back marker is transport, not a reason - strip it
# so the NEEDS_CHANGES findings classify on their own keywords.
_RETRY_PREFIX_RE = re.compile(r"(?i)^\s*auto-?retry\s+\S+:\s*")
_REASON_RULES = (
    ("verify", re.compile(r"verify|test|not safe|lint", re.I)),
    ("harness", re.compile(r"stale|conflict|rebase|died|dead|resume cap"
                           r"|requeue|auto-?retry", re.I)),
    ("process", re.compile(r"empty|not pushed|no commits|nothing pushed", re.I)),
    ("scope", re.compile(r"off-scope|scope|incomplete|unfinished|missing"
                         r"|partial|criteria", re.I)),
)


def item_id(item: dict) -> str:
    """First 12 hex chars of sha1(repo|directive|started) - stable across
    runs, so a before run and an after run name the same ids."""
    key = (f"{item.get('repo')}|{item.get('directive')}"
           f"|{item.get('started')}")
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]


def reason_class(note: str) -> str:
    """A coarse class for a send-back note: verify | harness | process |
    scope | unknown, first matching keyword rule wins."""
    text = _RETRY_PREFIX_RE.sub("", str(note or ""))
    for name, rx in _REASON_RULES:
        if rx.search(text):
            return name
    return "unknown"


def load(pin_file) -> dict | None:
    """The stored pin {"created","limit","items"}, or None when the file is
    absent or unreadable - None is what triggers a fresh selection."""
    try:
        data = json.loads(Path(pin_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("items"), list) else None


def _sendback_note(state, started: str) -> str:
    """The note of the first transition out of `Review` after the attempt
    whose dispatch logged `started` (Review -> Blocked/Queued/Approved, or a
    re-dispatch's -> In progress). '' when the attempt or the transition
    does not resolve."""
    from agentflow_loop import scorecard
    transitions = []
    for raw in getattr(state, "log", ()) or ():
        m = scorecard._LINE_RE.match(str(raw).strip().lstrip("- ").strip())
        if m:
            transitions.append(m)
    cur, end = None, None
    for i, m in enumerate(transitions):
        if m.group("new").strip() == "In progress":
            cur = m.group("at")
        elif m.group("old").strip() == "In progress" and cur == started:
            end = i
            break
    if end is None:
        return ""
    for m in transitions[end + 1:]:
        old, new = m.group("old").strip(), m.group("new").strip()
        if old == "Review" or new == "In progress":
            return "" if new == "Done" else (m.group("note") or "").strip()[:NOTE_CHARS]
    return ""


def sendback_detail(workspace, item: dict) -> dict:
    """{"sendback_reason", "reason_class"} for one item: the queue log's own
    send-back note re-read from the directive file, keyword-classified.
    Accept-labelled items and unreadable logs carry empty/unknown."""
    if item.get("label") != "sendback":
        return {"sendback_reason": "", "reason_class": ""}
    path = (Path(workspace) / str(item.get("repo") or "") / "docs"
            / "directives" / str(item.get("directive") or ""))
    try:
        from directive_queue_mcp import store
        state = store.read_state(path)
    except Exception:                                            # noqa: BLE001
        return {"sendback_reason": "", "reason_class": "unknown"}
    note = _sendback_note(state, str(item.get("started") or ""))
    return {"sendback_reason": note, "reason_class": reason_class(note)}


def save(pin_file, items: list[dict], *, limit: int, workspace) -> Path:
    """Write the pin file for `items` (each entry enriched with the send-back
    note and its class, both also kept on the item for the report)."""
    pin_file = Path(pin_file)
    entries = []
    for item in items:
        detail = sendback_detail(workspace, item)
        item.update(detail)
        entries.append({"id": item_id(item), "repo": item.get("repo"),
                        "directive": item.get("directive"),
                        "started": item.get("started"),
                        "label": item.get("label"), **detail})
    pin_file.parent.mkdir(parents=True, exist_ok=True)
    data = {"created": datetime.now().isoformat(timespec="seconds"),
            "limit": limit, "items": entries}
    pin_file.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")
    return pin_file


def choose(items: list[dict], limit: int, *, pin_file, workspace):
    """(selected, missing, skip_hist, replayed). A stored pin file wins:
    judge exactly its ids, each resolved item re-checked for skip reasons
    and carrying the stored send-back reason; an unresolvable id is
    `missing`, never replaced. No file: the usual scoreable selection, then
    the pin is written when enough items qualified."""
    from agentflow_loop import eval_judge_select
    data = load(pin_file)
    if data is not None:
        by_id = {item_id(i): i for i in items}
        selected, missing = [], []
        for entry in data.get("items") or []:
            found = by_id.get(str(entry.get("id") or ""))
            if found is None:
                missing.append(entry)
                continue
            found["sendback_reason"] = str(entry.get("sendback_reason") or "")
            found["reason_class"] = (
                str(entry.get("reason_class") or "")
                or (reason_class(found["sendback_reason"])
                    if found["sendback_reason"] else ""))
            if not found.get("skip"):
                reason = eval_judge_select.skip_reason(found)
                if reason:
                    found["skip"] = reason
            selected.append(found)
        hist: dict[str, int] = {}
        for it in selected:
            if it.get("skip"):
                hist[str(it["skip"])] = hist.get(str(it["skip"]), 0) + 1
        if missing:
            hist["missing"] = len(missing)
        return selected, missing, hist, True
    selected, hist = eval_judge_select.select_scoreable(items, limit)
    if len(selected) >= eval_judge_select.MIN_SCOREABLE:
        save(pin_file, selected, limit=limit, workspace=workspace)
    return selected, [], hist, False
