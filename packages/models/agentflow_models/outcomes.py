"""Success rate per model: this install's runs.jsonl joined to the
supervisor's run records.

runs.jsonl (the path `agentflow_budget.devin` already reads) is the queue's
launch ledger - `{repo, file, agent, pid, started, log}` per dispatch. The
devin harness's RunRecord files carry `model` and `state`. The two share the
dispatch log path exactly, and repo + directive + pid besides - the join is on
log first, then (repo, directive) with the nearest `started` as fallback.
Read-only throughout.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

# Run states that mean the run is finished (devin_cli_mcp.runs.STATES minus
# "running"). "reported" is terminal but unverified either way.
TERMINAL_STATES = frozenset({
    "reported", "verified", "failed_verification", "refused",
    "stalled", "exited_unreported", "work_uncommitted",
})

UNKNOWN = "unknown"


@dataclass
class Outcome:
    model: str
    runs: int = 0
    states: dict = field(default_factory=dict)

    @property
    def terminal(self) -> int:
        return sum(n for state, n in self.states.items() if state in TERMINAL_STATES)

    @property
    def verified(self) -> int:
        return self.states.get("verified", 0)

    @property
    def success(self) -> float | None:
        """verified / terminal states; None until a run has finished."""
        return self.verified / self.terminal if self.terminal else None


def _get(record, key):
    if isinstance(record, dict):
        return record.get(key)
    return getattr(record, key, None)


def _records(runs_file) -> list[dict]:
    """Every dict line of runs.jsonl; a malformed line is skipped, never fatal."""
    try:
        text = Path(runs_file).read_text(encoding="utf-8")
    except (OSError, TypeError):
        return []
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _norm(path) -> str | None:
    if not path:
        return None
    try:
        return os.path.normpath(str(path)).lower()
    except (OSError, TypeError, ValueError):
        return None


def _match(rec: dict, by_log: dict, by_key: dict):
    """The RunRecord for one runs.jsonl line: same log path, else a record
    that never recorded one - same (repo, directive), same pid when present,
    else the closest `started` stamp. A record whose log is set but different
    is a different run, never a fallback."""
    hit = by_log.get(_norm(rec.get("log")))
    if hit is not None:
        return hit
    candidates = [
        r for r in by_key.get(
            (str(rec.get("repo") or "").lower(),
             str(rec.get("file") or "").lower()), ())
        if not _get(r, "log")
    ]
    if not candidates:
        return None
    pid = rec.get("pid")
    for r in candidates:
        try:
            if pid is not None and int(_get(r, "pid")) == int(pid):
                return r
        except (TypeError, ValueError):
            continue
    if len(candidates) == 1:
        return candidates[0]
    started = str(rec.get("started") or "")
    return min(candidates,
               key=lambda r: abs(_seconds(str(_get(r, "started") or ""), started)))


def _seconds(a: str, b: str) -> float:
    from datetime import datetime
    try:
        return (datetime.fromisoformat(a) - datetime.fromisoformat(b)).total_seconds()
    except ValueError:
        return float("inf")


def _default_records() -> list:
    """The supervisor's own store; a missing/broken harness reads as no runs."""
    try:
        from devin_cli_mcp import runs
        return runs.all_records()
    except Exception:
        return []


def per_model(runs_file, records=None) -> dict[str, Outcome]:
    """runs.jsonl x RunRecord.state -> per-model outcome counts.

    A line without `started` is a kill marker, not a launch; a line with no
    matching run record (non-devin agents, pre-harness runs) carries no model
    or state and is skipped."""
    if records is None:
        records = _default_records()
    by_log = {}
    by_key: dict[tuple[str, str], list] = {}
    for record in records:
        norm = _norm(_get(record, "log"))
        if norm:
            by_log[norm] = record
        key = (str(_get(record, "repo") or "").lower(),
               str(_get(record, "directive") or "").lower())
        by_key.setdefault(key, []).append(record)

    out: dict[str, Outcome] = {}
    for rec in _records(runs_file):
        if not rec.get("started"):
            continue
        record = _match(rec, by_log, by_key)
        if record is None:
            continue
        model = str(_get(record, "model") or UNKNOWN)
        state = str(_get(record, "state") or UNKNOWN)
        row = out.setdefault(model, Outcome(model=model))
        row.runs += 1
        row.states[state] = row.states.get(state, 0) + 1
    return out


def _tokens_text(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.0f}K"
    return str(n)


def report_text(usage_by_model: dict, outcomes_by_model: dict) -> str:
    """The `agentflow models report` table - one line per model: sessions,
    tokens, credits, ACU, runs and the verified/terminal success rate."""
    names = set(usage_by_model) | set(outcomes_by_model)
    if not names:
        return "no usage or run data yet"
    rows = []
    for name in names:
        u = usage_by_model.get(name)
        o = outcomes_by_model.get(name)
        ok = "-"
        if o is not None and o.success is not None:
            ok = f"{o.verified}/{o.terminal} ({o.success:.0%})"
        rows.append((
            name,
            u.sessions if u else 0,
            u.tokens if u else 0,
            u.credits if u else 0.0,
            u.acu if u else 0.0,
            o.runs if o else 0,
            ok,
        ))
    rows.sort(key=lambda r: (-r[3], -r[2], r[0]))
    lines = [f"{'model':28} {'sess':>4} {'tokens':>8} {'credits':>8} "
             f"{'acu':>6} {'runs':>4}  verified"]
    for name, sess, tokens, credits, acu, runs, ok in rows:
        lines.append(f"{name:28} {sess:>4} {_tokens_text(tokens):>8} "
                     f"{credits:>8.2f} {acu:>6.2f} {runs:>4}  {ok}")
    return "\n".join(lines)
