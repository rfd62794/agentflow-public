"""The lane record: one clean row per specialist attempt, for measuring cheap
lanes now and training per-lane models later.

Every ladder attempt (agentflow_agents.ladder.run) can land here as one JSON
line in `<state_dir>/agents/lane_records.jsonl`: which specialist, which lane
and model, whether the answer passed the output contract, how long it took,
and the prompt, raw answer and validated note text. A later grade - a
reviewer's verdict on the note, a human's accept or reject - joins by `id`
through `<state_dir>/agents/lane_outcomes.jsonl` (record_outcome), so a row
carries both the automatic contract check and the downstream judgement.

Clean by construction:
- every text field passes the egress scrub
  (agentflow_loop.free_shadow_scrub.egress: secrets, token shapes, the
  secrets_file path and home-directory usernames) BEFORE it is truncated, so
  a token cut mid-shape cannot slip through;
- each text field is capped at `[agents] record_max_chars` (default 20000);
- the files live under state_dir, never in a checkout, and nothing here
  sends them anywhere. A fine-tune export is a separate, deliberate step.

`[agents] record = false` turns recording off for an install.
"""

from __future__ import annotations

import json
import os
import uuid
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path

VERSION = 1
RECORDS = "lane_records.jsonl"
OUTCOMES = "lane_outcomes.jsonl"
DEFAULT_MAX_CHARS = 20000
TEXT_FIELDS = ("prompt", "answer", "note", "error")
OUTCOME_VALUES = ("accepted", "rejected", "partial")


def enabled(settings) -> bool:
    value = (getattr(settings, "agents", None) or {}).get("record", True)
    return str(value).strip().lower() not in ("false", "0", "no", "off")


def max_chars(settings) -> int:
    raw = (getattr(settings, "agents", None) or {}).get("record_max_chars", DEFAULT_MAX_CHARS)
    try:
        return max(200, int(raw))
    except (TypeError, ValueError):
        return DEFAULT_MAX_CHARS


def records_dir(state_dir) -> Path:
    return Path(state_dir) / "agents"


def _scrubber(settings):
    secrets_file = getattr(settings, "secrets_file", None)
    try:
        from agentflow_loop import free_shadow_scrub

        def clean(text, limit):
            return free_shadow_scrub.egress(text, secrets_file=secrets_file, limit=limit)
        return clean
    except Exception:
        # No scrubber importable means no safe way to keep text: drop it.
        return lambda text, limit: "[not recorded: scrubber unavailable]"


def clean_record(row: dict, settings) -> dict:
    """`row` as it may be stored: text fields scrubbed then capped, context
    values scrubbed, an id/version/timestamp added."""
    scrub = _scrubber(settings)
    limit = max_chars(settings)
    out = dict(row)
    for key in TEXT_FIELDS:
        value = out.get(key)
        if value is None:
            continue
        out[key] = scrub(str(value), limit)
    context = out.get("context") or {}
    out["context"] = {str(k): scrub(str(v), 500) for k, v in context.items()}
    out.setdefault("id", uuid.uuid4().hex)
    out["v"] = VERSION
    out.setdefault("ts", datetime.now(UTC).isoformat(timespec="seconds"))
    install = str(getattr(settings, "name", "") or "")
    if install:
        out.setdefault("install", install)
    return out


def append(state_dir, row: dict, name: str = RECORDS) -> None:
    """One row as one O_APPEND write (looped only if the OS writes short), so
    two processes recording at once cannot interleave lines; the file is
    owner-only (it holds prompts)."""
    directory = records_dir(state_dir)
    directory.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0)
    fd = os.open(directory / name, flags, 0o600)
    try:
        view = memoryview(data)
        while view:
            # os.write may write fewer bytes than asked (signal, full pipe);
            # keep going so a row is never left half-written.
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("lane record write made no progress")
            view = view[written:]
    finally:
        os.close(fd)


def recorder_for(settings):
    """The recorder ladder.run takes, or None when recording is off or the
    install has no state_dir. Every write is best-effort: ladder.run already
    swallows a recorder failure, so a full disk never fails a lane."""
    state_dir = getattr(settings, "state_dir", None)
    if not state_dir or not enabled(settings):
        return None

    def record(row: dict) -> None:
        append(state_dir, clean_record(row, settings))
    return record


def record_outcome(state_dir, record_id: str, outcome: str, *, by: str, note: str = "",
                   settings=None) -> dict:
    """A downstream grade for one record: accepted, rejected or partial, and
    who said so. Appended, never rewritten - the latest row for an id wins.
    The free-text note passes the same scrub as the record's own text."""
    if outcome not in OUTCOME_VALUES:
        raise ValueError(f"outcome must be one of {OUTCOME_VALUES}, got {outcome!r}")
    row = {"v": VERSION, "id": str(record_id), "outcome": outcome, "by": str(by),
           "note": _scrubber(settings)(str(note), 500) if note else "",
           "ts": datetime.now(UTC).isoformat(timespec="seconds")}
    append(state_dir, row, OUTCOMES)
    return row


def _read(path: Path) -> list[dict]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    rows = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def load(state_dir) -> list[dict]:
    """Every record with its latest outcome joined in as `outcome` (or None)."""
    directory = records_dir(state_dir)
    outcomes = {}
    for row in _read(directory / OUTCOMES):
        outcomes[row.get("id")] = row.get("outcome")
    rows = _read(directory / RECORDS)
    for row in rows:
        row["outcome"] = outcomes.get(row.get("id"))
    return rows


def summary(state_dir) -> list[dict]:
    """Per (agent, lane, spec): attempts, contract passes, pass rate, how
    often it was a fallback rung, graded accepts/rejects, and the training
    pool - attempts that passed the contract and were not rejected
    downstream. Sorted by agent, then cheapest lane first."""
    from agentflow_agents.ladder import MODEL_LANES
    groups: dict = defaultdict(lambda: {"attempts": 0, "passed": 0, "fallback": 0,
                                        "accepted": 0, "rejected": 0, "seconds": 0.0})
    for row in load(state_dir):
        key = (str(row.get("agent")), str(row.get("lane")), str(row.get("spec")))
        group = groups[key]
        group["attempts"] += 1
        group["passed"] += 1 if row.get("ok") else 0
        group["fallback"] += 1 if (row.get("rung") or 0) > 0 else 0
        group["seconds"] += float(row.get("seconds") or 0.0)
        if row.get("outcome") == "accepted":
            group["accepted"] += 1
        elif row.get("outcome") == "rejected":
            group["rejected"] += 1
        if row.get("ok") and row.get("outcome") != "rejected":
            group["training_pool"] = group.get("training_pool", 0) + 1
    out = []
    for (agent, lane, spec), group in groups.items():
        attempts = group["attempts"]
        out.append({
            "agent": agent, "lane": lane, "spec": spec, "attempts": attempts,
            "passed": group["passed"],
            "pass_rate": round(group["passed"] / attempts, 3) if attempts else 0.0,
            "fallback": group["fallback"], "accepted": group["accepted"],
            "rejected": group["rejected"],
            "training_pool": group.get("training_pool", 0),
            "mean_seconds": round(group["seconds"] / attempts, 2) if attempts else 0.0,
        })
    rank = {lane: i for i, lane in enumerate(MODEL_LANES)}
    out.sort(key=lambda r: (r["agent"], rank.get(r["lane"], 99), r["spec"]))
    return out
