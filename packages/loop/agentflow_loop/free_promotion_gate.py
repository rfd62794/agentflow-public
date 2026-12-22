"""The free lane's promotion gate: advisory -> prescreen (Free_Promotion_Gate).

free_ramp's advisory/gated/autonomous ladder is left exactly as it is - this
module is a second, stricter rule for the one step that matters: letting a
free verdict go first, with a stronger reviewer confirming what it would
merge or is unsure about. The floors are hard-coded; [free.promotion] in the
config may only make them stricter (each applied as max(config, floor)), so
no config edit can loosen the gate, and no config switch can add a workload
to ELIGIBLE. A workload that writes code, drafts or mail is structurally
refused - Robert's standing rule (free-model *code* only after the harness
eval) is enforced here, not in config.

State is its own file, <state_dir>/free/prescreen.json, so the gate and the
ramp cannot corrupt each other. A missing, unreadable or malformed file
reads as all-advisory - fail closed, same discipline as ramp.json.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime
from pathlib import Path

from agentflow_free import outcomes
from agentflow_loop import free_ramp
from agentflow_loop.free_ramp_joiners import _age_s, _id_parts

try:
    from agentflow_loop import free_shadow_joiner
except Exception:                                   # noqa: BLE001
    free_shadow_joiner = None

#: The only workloads the gate can ever move. review-triage and shadow-review
#: are verdict workloads - they look at a change and say merge-or-not; they
#: never write code, directives or mail.
ELIGIBLE = ("review-triage", "shadow-review")

#: Hard-coded promotion floors. Config may only raise them.
MIN_SAMPLES = 100
MIN_PRECISION = 0.95
MIN_RISKY = 10
DEMOTE_WINDOW = 50
DEMOTE_BELOW = 0.90
COOLDOWN_S = 86400

STAGES = ("advisory", "prescreen")
STATE_FILE = "prescreen.json"

#: A workload whose name carries any of these markers writes code, drafts or
#: fixes - refused promotion even if it is ever added to ELIGIBLE
#: (belt-and-braces for Robert's free-code rule; covers skeletal-draft and
#: mail-draft today).
CODE_MARKERS = ("code", "draft", "fix", "aider", "patch")
CODE_NAMES = ("eval-digest",)


# ---- config + eligibility ---------------------------------------------------


def _refused(workload) -> bool:
    """True for a code-writing/drafting workload - refused promotion even if
    it is in (or is later added to) ELIGIBLE."""
    name = str(workload or "").lower()
    return name in CODE_NAMES or any(m in name for m in CODE_MARKERS)


def _eligible(workload) -> bool:
    return workload in ELIGIBLE and not _refused(workload)


def _floor(raw, key, floor):
    """max(config, floor): a config value may only make the gate stricter."""
    try:
        got = raw.get(key)
        return max(type(floor)(got), floor) if got is not None else floor
    except (TypeError, ValueError):
        return floor


def _cfg(settings) -> dict:
    """[free.promotion] over the floors. _read_free is a passthrough, so the
    sub-table arrives on its own - no schema change needed or wanted."""
    raw = (getattr(settings, "free", None) or {}).get("promotion")
    raw = raw if isinstance(raw, dict) else {}
    return {"min_samples": _floor(raw, "min_samples", MIN_SAMPLES),
            "min_precision": _floor(raw, "min_precision", MIN_PRECISION),
            "min_risky": _floor(raw, "min_risky", MIN_RISKY),
            "cooldown_s": _floor(raw, "cooldown_s", COOLDOWN_S)}


# ---- state --------------------------------------------------------------------


def _state_path(settings):
    state_dir = getattr(settings, "state_dir", None)
    return Path(state_dir) / "free" / STATE_FILE if state_dir else None


def _load_state(settings) -> dict:
    path = _state_path(settings)
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path else {}
    except (OSError, ValueError, TypeError):
        data = {}
    return data if isinstance(data, dict) else {}


def _save_state(settings, state: dict) -> None:
    """tmp-write + os.replace, the free_ramp._save_state discipline."""
    path = _state_path(settings)
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(state, indent=2, sort_keys=True, default=str) + "\n")
    os.replace(tmp, path)


def _log(settings, line: str) -> None:
    try:
        from agentflow_loop import tick
        tick._log(settings, line)
    except Exception:                                   # noqa: BLE001
        pass


def stage_for(settings, workload) -> str:
    """The single read. advisory on any doubt - a missing/unreadable state,
    an unknown stage value, or any workload outside ELIGIBLE."""
    if not _eligible(workload):
        return "advisory"
    try:
        entry = (_load_state(settings).get("workloads") or {}).get(workload) or {}
        stage = str(entry.get("stage") or "")
    except Exception:                                   # noqa: BLE001
        stage = ""
    return stage if stage in STAGES else "advisory"


# ---- the evidence --------------------------------------------------------------


def rows_for(settings, workload) -> list:
    """The workload's resolved ledger rows with every protected-repo row
    removed (protected rows are neither evidence nor ever eligible), newest
    last."""
    path = free_ramp._outcomes_path(settings)
    if path is None:
        return []
    protected = getattr(settings, "protected", None) or frozenset()
    try:
        rows = outcomes.resolved(path, workload)
    except Exception:                                   # noqa: BLE001
        return []
    return [r for r in rows if _id_parts(r.get("id"))[0] not in protected]


def _is_false_safe(row) -> bool:
    workload = str(row.get("workload") or "")
    prediction = str(row.get("prediction") or "")
    if workload == "review-triage":
        # said fine, was not - the miss that costs a bad merge
        return prediction == "PASS" and str(row.get("outcome") or "") == "wrong"
    if workload == "shadow-review" and free_shadow_joiner is not None:
        return free_shadow_joiner.false_safe(
            prediction, free_shadow_joiner.truth_of(row.get("note")))
    return False


def risky_set(rows) -> list:
    """The rows whose truth was bad: review-triage PASS+wrong (false-safe)
    plus FLAG+correct (the lane saw a real problem); shadow-review truth
    FIX or HOLD. A gate that has never seen a bad row has not been tested."""
    out = []
    for r in rows:
        workload = str(r.get("workload") or "")
        prediction = str(r.get("prediction") or "")
        verdict = str(r.get("outcome") or "")
        if workload == "review-triage":
            if (prediction == "PASS" and verdict == "wrong") \
                    or (prediction == "FLAG" and verdict == "correct"):
                out.append(r)
        elif workload == "shadow-review" and free_shadow_joiner is not None:
            if free_shadow_joiner.truth_of(r.get("note")) in ("FIX", "HOLD"):
                out.append(r)
    return out


def false_safe_count(rows) -> int:
    return sum(1 for r in rows if _is_false_safe(r))


def _since_move(row, moved_at) -> bool:
    """Resolved at-or-after the last move. An unstamped row counts as new:
    fail closed."""
    if not moved_at:
        return True
    at = str(row.get("resolved_at") or row.get("at") or "")
    return not at or at >= str(moved_at)


# ---- the decision ----------------------------------------------------------------


def decide(workload, current, rows, cfg, moved_at=None) -> tuple[str, str]:
    """(stage, reason), deterministic, one step only.

    advisory -> prescreen needs all four at once: enough resolved rows,
    precision over the whole history, a risky set that proves the gate has
    been tested, and zero false-safes across all of it. prescreen ->
    advisory on either trigger: the newest DEMOTE_WINDOW precision under
    DEMOTE_BELOW, or a false-safe resolved since the last move. The reason
    names the failing condition - it is what the report prints."""
    if not _eligible(workload):
        return "advisory", "workload not eligible"
    stage = current if current in STAGES else "advisory"
    risky = risky_set(rows)
    score, samples = free_ramp.precision(rows, max(len(rows), 1))
    if stage == "prescreen":
        fresh = [r for r in risky
                 if _is_false_safe(r) and _since_move(r, moved_at)]
        if fresh:
            return "advisory", \
                f"{len(fresh)} false-safe(s) resolved since last move"
        dscore, _dsamples = free_ramp.precision(rows, DEMOTE_WINDOW)
        if dscore < DEMOTE_BELOW:
            return "advisory", (f"newest {DEMOTE_WINDOW} precision "
                                f"{dscore:.2f} below {DEMOTE_BELOW}")
        return "prescreen", "holds: no demotion trigger"
    if samples < cfg["min_samples"]:
        return "advisory", \
            f"only {samples} resolved rows, need {cfg['min_samples']}"
    if score < cfg["min_precision"]:
        return "advisory", \
            f"precision {score:.2f} below {cfg['min_precision']}"
    if len(risky) < cfg["min_risky"]:
        return "advisory", \
            f"only {len(risky)} risky rows, need {cfg['min_risky']}"
    if false_safe_count(risky):
        return "advisory", \
            f"{false_safe_count(risky)} false-safe(s) in risky history"
    return "prescreen", (f"earned: {samples} resolved, precision {score:.2f}, "
                         f"{len(risky)} risky, 0 false-safe")


# ---- the sweep --------------------------------------------------------------------


def sweep(settings, now: datetime | None = None) -> dict:
    """decide() per eligible workload, then persist prescreen.json. No model
    calls - pure arithmetic over the ledger. A raised error in one workload
    is a logged line, never a dead sweep. At most one move per workload per
    cooldown_s, recorded as moved_at."""
    now = now or datetime.now()
    cfg = _cfg(settings)
    state = _load_state(settings)
    workloads = state.setdefault("workloads", {})
    cooldown_s = int(cfg["cooldown_s"])
    out: dict = {}
    for name in ELIGIBLE:
        try:
            entry = workloads.get(name)
            entry = entry if isinstance(entry, dict) else {}
            current = entry.get("stage") \
                if entry.get("stage") in STAGES else "advisory"
            moved_at = str(entry.get("moved_at") or "")
            rows = rows_for(settings, name)
            new, reason = decide(name, current, rows, cfg,
                                 moved_at=moved_at or None)
            if current == "advisory" and new == "prescreen" and moved_at \
                    and _age_s(moved_at, now) < cooldown_s:
                new = current
                reason = (f"cooldown: {int(_age_s(moved_at, now))}s "
                          f"since last move < {cooldown_s}s")
            if new != current:
                _log(settings,
                     f"promotion gate: {name} {current} -> {new} ({reason})")
                moved_at = now.isoformat(timespec="seconds")
            score, samples = free_ramp.precision(rows, max(len(rows), 1))
            risky = risky_set(rows)
            record = {"stage": new, "moved_at": moved_at or None,
                      "reason": reason, "samples": samples,
                      "precision": round(score, 3), "risky": len(risky),
                      "false_safe": false_safe_count(risky),
                      "last_evaluated": now.isoformat(timespec="seconds")}
            workloads[name] = record
            out[name] = dict(record)
        except Exception as exc:                        # noqa: BLE001
            _log(settings, f"promotion gate: {name} raised: {exc}")
            out[name] = {"stage": stage_for(settings, name)}
    try:
        _save_state(settings, state)
    except Exception as exc:                            # noqa: BLE001
        _log(settings, f"promotion gate: state save raised: {exc}")
    return out


# ---- the report --------------------------------------------------------------------


def status_lines(settings) -> list:
    """The `free outcomes` gate table: per eligible workload the stage, each
    floor as measured/required, the false-safe count and the last decide()
    reason - the line that says 'not yet' in plain text."""
    cfg = _cfg(settings)
    state = _load_state(settings)
    workloads = state.get("workloads") or {}
    lines = ["", "promotion gate (advisory -> prescreen):",
             f"{'workload':<16} {'stage':<10} {'samples':>10} "
             f"{'precision':>12} {'risky':>8} {'fs':>3}  last reason"]
    for name in ELIGIBLE:
        e = workloads.get(name) or {}
        lines.append(
            f"{name:<16} {str(e.get('stage') or 'advisory'):<10} "
            f"{int(e.get('samples') or 0):>4}/{cfg['min_samples']:<5} "
            f"{float(e.get('precision') or 0.0):>5.2f}/"
            f"{cfg['min_precision']:<5.2f} "
            f"{int(e.get('risky') or 0):>3}/{cfg['min_risky']:<4} "
            f"{int(e.get('false_safe') or 0):>3}  {e.get('reason') or '-'}")
    return lines
