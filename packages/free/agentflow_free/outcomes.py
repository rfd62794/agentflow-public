"""The free lane's prediction/outcome ledger: free_outcomes.jsonl (Free_Lane_Ramp).

usage.jsonl counts calls; scorecard.json counts eval pass/fail - but until this
file nothing joined a free-model *prediction* ("this Review row looks stale",
"this death was a quota kill") to the *outcome* that later proves it right or
wrong. This module is that join's store: append-only JSONL under
<state_dir>/free/, on the death_classifier seam discipline - the module owns
the record SHAPE, the caller owns the path (death_classifier._append's pattern,
usage.record's append-only write). Nothing here imports agentflow_loop.

One prediction = one line: {workload, id, prediction, outcome, at, model,
provider} with outcome null. The verdict joins as a SECOND line with the same
(workload, id) and outcome set - the file stays append-only and the latest
outcome line for a key wins. Manual ratings write through the same row shape
(`agentflow free outcome`).

A row may carry `shadow: true` (the free-shadow-replay directive: a labelled
production input replayed through the lane, scored against what happened).
Shadow rows live in the same file but are a parallel ledger: every read API
takes a `shadow` flag defaulting False, so the live view - predictions,
pending, resolved, the ramp's precision - never counts them, and a shadow
pair never resolves or displaces a live prediction with the same key.

Never raises. A missing dir, an unwritable file, a malformed prior line all
read as no records - the record is advisory; no workload's handling may fail
over it (the _record_unknown/scheduler discipline).

Beside the ledger sits acted.json: {prediction id: {"action", "at"}} - the
record of the lane's own actions ON a prediction (a verify-queue reorder, a
prescreen demotion, a defer). The per-(provider, kind) precision join reads
it to keep an outcome the prediction itself influenced out of the provider's
score (Free_Lane_Limits_Fail_Closed); it is a dict file, not a ledger row, so
predictions()/resolved() never see it.
"""

from __future__ import annotations

import difflib
import json
import os
import tempfile
from datetime import datetime
from pathlib import Path

OUTCOMES_FILE = "free_outcomes.jsonl"
ACTED_FILE = "acted.json"

#: The verdict vocabulary. `discarded` = the outcome never materialised (the
#: draft was never sent, the file never appeared) - it scores like `wrong`
#: but names a different miss.
VERDICTS = ("correct", "wrong", "partial", "discarded")

#: The score a verdict contributes to a workload's precision window.
SCORES = {"correct": 1.0, "partial": 0.5, "wrong": 0.0, "discarded": 0.0}

#: note_sent's "edited" threshold: the difflib ratio at which a sent body
#: counts as an edit of the draft rather than a different body entirely.
PARTIAL_OVERLAP = 0.5


def _stamp(at) -> str:
    if at is None:
        return datetime.now().isoformat(timespec="seconds")
    if hasattr(at, "isoformat"):
        return at.isoformat(timespec="seconds")
    return str(at)


def _append(path, record: dict) -> dict | None:
    """One line appended, or None when the store is unreachable. Advisory:
    a failed write is reported by the return value, never raised."""
    try:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")
        return record
    except (OSError, TypeError, ValueError):
        return None


def rows(path) -> list[dict]:
    """Every well-formed object row in the file, in append order. Malformed
    lines, a missing file and a missing dir all read as no records."""
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except (OSError, TypeError):
        return []
    out = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def _shadowed(row: dict) -> bool:
    """A shadow-replay row: a labelled input replayed through the lane, scored
    against what happened - never a live-precision sample."""
    return bool((row or {}).get("shadow"))


def record_prediction(path, *, workload: str, id: str, prediction,
                      model: str | None = None, provider: str | None = None,
                      fewshot=None, input_head=None, at=None,
                      shadow: bool = False) -> dict | None:
    """The prediction half of a join: the free output's structured claim (a
    label, a verdict, a digest body hash) keyed by the caller's stable id.
    `fewshot` records how many retrieved cases rode the prompt (0 when the
    gate was off or under the floor - Free_Lane_Fewshot); `input_head` is
    the redacted head the lane sent, the retrieval corpus those cases are
    embedded from. Both are optional: rows written before the lane grew
    retrieval simply lack them (and read as fewshot 0). `shadow` marks a
    replay row so live reads skip it."""
    if not workload or not id:
        return None
    rec = {"workload": str(workload), "id": str(id),
           "prediction": prediction, "outcome": None,
           "at": _stamp(at), "model": model, "provider": provider}
    if fewshot is not None:
        rec["fewshot"] = fewshot
    if input_head:
        rec["input_head"] = str(input_head)
    if shadow:
        rec["shadow"] = True
    return _append(path, rec)


def _latest_outcome(all_rows: list[dict], workload: str, id: str,
                    *, shadow: bool = False) -> dict | None:
    found = None
    for row in all_rows:
        if (row.get("workload") == workload and row.get("id") == id
                and row.get("outcome") is not None
                and _shadowed(row) == shadow):
            found = row
    return found


def record_outcome(path, *, workload: str, id: str, outcome: str,
                   note: str | None = None, at=None,
                   shadow: bool = False) -> dict | None:
    """The verdict half: a second line for the same (workload, id) with
    `outcome` set. Idempotent - a second identical verdict appends nothing
    and returns the row already on file; a different verdict appends, and
    the latest line wins. `shadow` scopes the join to shadow rows only - a
    shadow verdict never resolves a live prediction's key."""
    if not workload or not id or outcome not in VERDICTS:
        return None
    try:
        existing = _latest_outcome(rows(path), workload, id, shadow=shadow)
    except Exception:                                   # noqa: BLE001
        existing = None
    if existing is not None and existing.get("outcome") == outcome \
            and (existing.get("note") or None) == (note or None):
        return existing
    rec = {"workload": str(workload), "id": str(id),
           "prediction": None, "outcome": outcome,
           "note": note, "at": _stamp(at),
           "model": None, "provider": None}
    if shadow:
        rec["shadow"] = True
    return _append(path, rec)


def predictions(path, workload: str | None = None,
                *, shadow: bool = False) -> list[dict]:
    """Every prediction row (outcome still null), resolved or not. The default
    `shadow=False` is the live view: shadow-replay rows read only under
    `shadow=True` and never enter a live precision window."""
    return _predictions(rows(path), workload, shadow)


def _predictions(all_rows, workload, shadow) -> list[dict]:
    return [r for r in all_rows
            if r.get("outcome") is None and r.get("id") is not None
            and _shadowed(r) == shadow
            and (workload is None or r.get("workload") == workload)]


def _latest_predictions(all_rows, workload, shadow) -> dict[tuple, dict]:
    """(workload, id) -> its latest prediction row, in latest-wins order: a
    re-predicted key (a shadow replay rerun) is one entry, never two."""
    preds: dict[tuple, dict] = {}
    for row in _predictions(all_rows, workload, shadow):
        key = (row.get("workload"), row.get("id"))
        preds.pop(key, None)
        preds[key] = row
    return preds


def _verdicts(all_rows, shadow) -> dict[tuple, dict]:
    latest: dict[tuple, dict] = {}
    for row in all_rows:
        if row.get("outcome") is not None and _shadowed(row) == shadow:
            latest[(row.get("workload"), row.get("id"))] = row
    return latest


def pending(path, workload: str | None = None,
            *, shadow: bool = False) -> list[dict]:
    """Prediction rows whose (workload, id) has no outcome line yet - the set
    the sweep's join pass works through. One row per key (latest wins), so a
    re-predicted input is worked once."""
    all_rows = rows(path)
    done = _verdicts(all_rows, shadow)
    return [r for k, r in _latest_predictions(all_rows, workload,
                                              shadow).items()
            if k not in done]


def join(all_rows, workload: str | None = None,
         *, shadow: bool = False) -> list[dict]:
    """resolved() over an already-loaded row list - the one join every
    reader shares (eval matrix, outcomes report), so none re-implements it
    and a shadow/replay row is never double-counted."""
    latest = _verdicts(all_rows, shadow)
    out = []
    for key, row in _latest_predictions(all_rows, workload, shadow).items():
        verdict = latest.get(key)
        if verdict is None:
            continue
        out.append({**row, "outcome": verdict.get("outcome"),
                    "note": verdict.get("note"),
                    "resolved_at": verdict.get("at")})
    return out


def resolved(path, workload: str | None = None,
             *, shadow: bool = False) -> list[dict]:
    """The joined rows: one per (workload, id) that has an outcome line, with
    the latest outcome's verdict and note overlaid. A re-predicted key (a
    shadow replay rerunning the same input) still counts once - the latest
    prediction row wins, the same latest-wins rule the outcome side uses.
    Unresolved prediction rows never appear here, so they never enter a
    precision window."""
    return join(rows(path), workload, shadow=shadow)


def precision(rows, window) -> tuple[float, int]:
    """(score, samples) over the newest `window` resolved rows: correct = 1,
    partial = 0.5, wrong/discarded = 0. Unresolved prediction rows never
    enter - the caller passes resolved() rows only. This IS the ramp's
    precision arithmetic (free_ramp.precision delegates here); every scorer
    of outcome verdicts shares it - none reimplements it."""
    scored = [r for r in rows if str(r.get("outcome") or "") in SCORES]
    recent = scored[-int(window):] if int(window) > 0 else []
    if not recent:
        return 0.0, 0
    return (sum(SCORES[str(r["outcome"])] for r in recent) / len(recent),
            len(recent))


def note_sent(path, *, workload: str, id: str, sent, drafted, at=None) -> dict | None:
    """The mail-draft seam: the call site invokes this after its real send.

    identical body = `correct` (sent-as-is); a high-overlap diff = `partial`
    (edited); a body that diverged entirely = `wrong`; `sent` None means the
    draft never went out at all = `discarded`. The verdict lands through the
    same idempotent record_outcome row as every other joiner writes.
    """
    if sent is None:
        verdict = "discarded"
    else:
        sent_text, draft_text = str(sent), str(drafted or "")
        if sent_text.strip() == draft_text.strip():
            verdict = "correct"
        else:
            ratio = difflib.SequenceMatcher(None, draft_text, sent_text).ratio()
            verdict = "partial" if ratio >= PARTIAL_OVERLAP else "wrong"
    return record_outcome(path, workload=workload, id=id, outcome=verdict, at=at)


# ---- acted: the lane's own actions on a prediction ---------------------------------


def _acted_path(path):
    """acted.json sits beside the outcomes file the caller passes."""
    try:
        return Path(path).parent / ACTED_FILE
    except TypeError:
        return None


def actions(path) -> dict:
    """{prediction id: {"action", "at"}} - the lane's recorded actions on
    predictions. Missing or unreadable -> {}."""
    ap = _acted_path(path)
    try:
        data = json.loads(ap.read_text(encoding="utf-8")) if ap else {}
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): v for k, v in data.items() if isinstance(v, dict)}


def record_action(path, *, id, action: str, at=None) -> dict | None:
    """First-write-wins: the lane acted on prediction `id` ("reorder",
    "defer", "prescreen") at `at`. The earliest action is the one that
    proves the prediction's own hand in whatever outcome later resolves, so
    a repeat reorder for the same id updates nothing."""
    ap = _acted_path(path)
    if ap is None or not id:
        return None
    acted = actions(path)
    key = str(id)
    if key in acted:
        return acted[key]
    acted[key] = {"action": str(action or ""), "at": _stamp(at)}
    try:
        ap.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=ap.parent, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(acted, indent=2, sort_keys=True,
                                    default=str) + "\n")
        os.replace(tmp, ap)
    except (OSError, TypeError, ValueError):
        return None
    return acted[key]
