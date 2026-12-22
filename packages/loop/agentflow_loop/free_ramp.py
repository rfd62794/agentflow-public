"""The free lane's per-workload promotion ramp: advisory -> gated -> autonomous.

Free_Lane_Ramp_Directive: nothing promotes on a hunch - a workload's stage
moves only when its measured precision over free_outcomes.jsonl proves out.
This module holds the stage state (<state_dir>/free/ramp.json), the
promotion/demotion arithmetic (pure, on the precheck.py seam pattern: inputs
passed in), and the flow-level sweep that joins outcomes then evaluates.

Stage discipline: a missing/unreadable ramp.json is all-advisory (fail closed -
absence of proof is stage zero, never stage three). One stage step per
evaluation, never a skip; at most one move per workload per cooldown_s; a
workload's [free.ramp.workloads.<name>] max_stage refuses promotion past it no
matter the precision - only a config edit lifts that.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_free import outcomes
from agentflow_loop.free_ramp_joiners import JOINERS, _id_parts, \
    _join_blocked_classify, _join_mail_draft, _join_review_triage, \
    _join_skeletal_draft

#: The ramp's stage ladder; a workload only ever moves one step per evaluation.
STAGES = ("advisory", "gated", "autonomous")

#: The seven workloads, each entering at advisory. eval-digest has no joiner
#: by design: its verdicts are manual ratings written through
#: `agentflow free outcome`.
WORKLOADS = ("review-triage", "blocked-classify", "skeletal-draft",
             "eval-digest", "mail-draft", "shadow-review", "shadow-review-ac")

RAMP_FILE = "ramp.json"
DEFER_FILE = "ramp_defer.json"

#: [free.ramp] defaults - agentflow.example.toml documents the same values.
DEFAULTS = {"window": 30, "min_samples": 10, "promote_at": 0.85,
            "demote_below": 0.60, "cooldown_s": 86400, "mail_min_lines": 20}

# ---- state ------------------------------------------------------------------


def _free_dir(settings):
    state_dir = getattr(settings, "state_dir", None)
    return Path(state_dir) / "free" if state_dir else None


def _outcomes_path(settings):
    from agentflow_free import outcomes
    folder = _free_dir(settings)
    return folder / outcomes.OUTCOMES_FILE if folder else None


def _ramp_path(settings):
    folder = _free_dir(settings)
    return folder / RAMP_FILE if folder else None


def _defer_path(settings):
    folder = _free_dir(settings)
    return folder / DEFER_FILE if folder else None


def _load_state(settings) -> dict:
    path = _ramp_path(settings)
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path else {}
    except (OSError, ValueError, TypeError):
        data = {}
    return data if isinstance(data, dict) else {}


def _save_state(settings, state: dict) -> None:
    """tmp-write + os.replace, the scheduler._save discipline."""
    path = _ramp_path(settings)
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(state, indent=2, sort_keys=True, default=str) + "\n")
    os.replace(tmp, path)


def _load_defer(settings) -> set:
    try:
        data = json.loads(_defer_path(settings).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError, AttributeError):
        return set()
    got = data.get("deferred") if isinstance(data, dict) else None
    return {str(s) for s in got} if isinstance(got, list) else set()


def _save_defer(settings, shas: set) -> None:
    path = _defer_path(settings)
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"deferred": sorted(shas)}) + "\n")
        os.replace(tmp, path)
    except OSError:
        pass


def _log(settings, line: str) -> None:
    try:
        from agentflow_loop import tick
        tick._log(settings, line)
    except Exception:                                   # noqa: BLE001
        pass


def _load_settings():
    """Settings where a caller never threaded them (a headless worker): the
    install's own agentflow.toml, or None - every caller then degrades to its
    non-ramp path."""
    try:
        from agentflow_loop import config
        return config.load()
    except Exception:                                   # noqa: BLE001
        return None


# ---- config + stage ----------------------------------------------------------


def ramp_cfg(settings) -> dict:
    """[free.ramp] over DEFAULTS. _read_free is _passthrough, so the sub-table
    and the per-workload [free.ramp.workloads.<name>] dicts arrive on their
    own - no schema change needed or wanted."""
    raw = (getattr(settings, "free", None) or {}).get("ramp")
    cfg = dict(DEFAULTS)
    if isinstance(raw, dict):
        for key in cfg:
            if key in raw:
                cfg[key] = raw[key]
        if isinstance(raw.get("workloads"), dict):
            cfg["workloads"] = raw["workloads"]
    return cfg


def workload_cfg(cfg: dict, name: str) -> dict:
    got = (cfg.get("workloads") or {}).get(name)
    return got if isinstance(got, dict) else {}


def stage_for(settings, workload: str) -> str:
    """The single read every emit path uses. A missing/unreadable ramp.json
    returns 'advisory' for every workload - fail closed."""
    try:
        entry = (_load_state(settings).get("workloads") or {}).get(workload) or {}
        stage = str(entry.get("stage") or "")
    except Exception:                                   # noqa: BLE001
        stage = ""
    return stage if stage in STAGES else "advisory"


# ---- the arithmetic (pure) ---------------------------------------------------


def precision(rows, window) -> tuple[float, int]:
    """(score, samples) over the newest `window` resolved rows - the
    arithmetic lives in agentflow_free.outcomes.precision (the ledger's own
    scorer) so the routing-quality join downstream of agentflow_free shares
    it instead of reimplementing it; this name stays the loop-side alias."""
    return outcomes.precision(rows, window)


def evaluate(workload: str, score: float, samples: int, current: str,
             cfg: dict, now=None) -> str:
    """One stage step, never a skip: promote when samples >= min_samples and
    score >= promote_at; demote when samples >= min_samples and score <
    demote_below; unchanged otherwise. A max_stage cap refuses promotion past
    it even at perfect precision - this is the deterministic hold on
    manual-label workloads, and only a config edit lifts it."""
    stage = current if current in STAGES else STAGES[0]
    own = workload_cfg(cfg, workload)
    try:
        min_samples = int(own.get("min_samples",
                                  cfg.get("min_samples", DEFAULTS["min_samples"])))
        promote_at = float(own.get("promote_at",
                                   cfg.get("promote_at", DEFAULTS["promote_at"])))
        demote_below = float(own.get("demote_below",
                                     cfg.get("demote_below", DEFAULTS["demote_below"])))
    except (TypeError, ValueError):
        min_samples, promote_at, demote_below = (
            DEFAULTS["min_samples"], DEFAULTS["promote_at"], DEFAULTS["demote_below"])
    if samples < min_samples:
        return stage
    idx = STAGES.index(stage)
    if score >= promote_at and idx < len(STAGES) - 1:
        cap = str(workload_cfg(cfg, workload).get("max_stage") or "")
        nxt = STAGES[idx + 1]
        if cap in STAGES and STAGES.index(cap) < STAGES.index(nxt):
            return stage
        return nxt
    if score < demote_below and idx > 0:
        return STAGES[idx - 1]
    return stage


# ---- the sweep's filesystem edge ----------------------------------------------


def _jsonl(path) -> list[dict]:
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


def _head_commit(d) -> str | None:
    try:
        from directive_queue_mcp import queue_block
        state = queue_block.parse(
            Path(d.path).read_text(encoding="utf-8", errors="replace"))
        return getattr(state, "head_commit", None) or None
    except Exception:                                   # noqa: BLE001
        return None


def default_seams(settings, now: datetime) -> SimpleNamespace:
    """The joiners' view of the world, read once per sweep - the thin
    filesystem edge the directive scopes to this entry point."""
    try:
        from directive_queue_mcp import scanner
        directives = list(scanner.scan_workspace(
            Path(getattr(settings, "workspace", ""))) or [])
    except Exception:                                   # noqa: BLE001
        directives = []
    by_key = {}
    for d in directives:
        path = getattr(d, "path", None)
        if path is not None:
            by_key[(str(getattr(d, "repo", "")), Path(path).name)] = d

    try:
        from agentflow_loop import headless
        death_dir = headless._death_dir()
    except Exception:                                   # noqa: BLE001
        death_dir = None

    state_dir = getattr(settings, "state_dir", None)
    human_signals: list = []
    if state_dir:
        try:
            from agentflow_loop import ledgers
            human_signals, _bad = ledgers.read(state_dir, "human-signal")
        except Exception:                               # noqa: BLE001
            human_signals = []

    def verify_report(repo, branch, sha):
        try:
            from agentflow_loop import verify_lane
            return verify_lane.stored_report(
                getattr(settings, "state_dir", None), repo, branch, sha)
        except Exception:                               # noqa: BLE001
            return None

    def draft_status(signature):
        slug = str(signature or "").lower()
        for d in directives:
            name = Path(str(getattr(d, "path", "") or "")).name.lower()
            if f"death-class-{slug}" in name.replace("_", "-"):
                return str(getattr(d, "queue_label", "") or "").strip() or "Draft"
        return None

    return SimpleNamespace(
        directives=directives,
        directive=lambda repo, file: by_key.get((repo, file)),
        head_commit=_head_commit,
        verify_report=verify_report,
        death_events=_jsonl(death_dir / "death_events.jsonl") if death_dir else [],
        unknowns=_jsonl(death_dir / "unknown_signatures.jsonl") if death_dir else [],
        human_signals=human_signals,
        draft_status=draft_status,
        now=now)


def sweep(settings, now: datetime | None = None, seams=None) -> dict:
    """Join pass then evaluate pass. Joiners write the outcome rows their
    verdicts can now see; each workload's window is recomputed and evaluate()
    applied. No model calls - join + evaluate is pure arithmetic over ledgers.
    A raised joiner is a logged line, never a dead sweep. Bounded: at most one
    stage move per workload per cooldown_s, recorded as moved_at."""
    now = now or datetime.now()
    ctx = seams or default_seams(settings, now)
    path = _outcomes_path(settings)
    join_errors = 0
    try:
        pending_rows = outcomes.pending(path) if path else []
    except Exception:                                   # noqa: BLE001
        pending_rows = []
    for row in pending_rows:
        joiner = JOINERS.get(str(row.get("workload") or ""))
        if joiner is None:
            continue
        try:
            verdict = joiner(row, ctx)
        except Exception as exc:                        # noqa: BLE001
            join_errors += 1
            _log(settings, f"free ramp: {row.get('workload')} joiner raised: {exc}")
            continue
        if verdict is not None:
            outcomes.record_outcome(path, workload=row["workload"], id=row["id"],
                                    outcome=verdict[0], note=verdict[1], at=now)
    cfg = ramp_cfg(settings)
    state = _load_state(settings)
    workloads = state.setdefault("workloads", {})
    out: dict = {}
    moves = []
    for name in WORKLOADS:
        entry = workloads.get(name) if isinstance(workloads.get(name), dict) else {}
        current = entry.get("stage") if entry.get("stage") in STAGES else STAGES[0]
        rows = outcomes.resolved(path, name) if path else []
        score, samples = precision(rows, cfg["window"])
        moved_at = str(entry.get("moved_at") or "")
        pre_clamp = evaluate(name, score, samples, current, cfg, now)
        from agentflow_loop import free_ramp_probation
        new, probation_state = free_ramp_probation.apply(
            settings, name, entry, rows, cfg, now, pre_clamp)
        if new != current:
            _log(settings,
                 f"free ramp: {name} {current} -> {new} ({score:.2f} over {samples})")
            moved_at = now.isoformat(timespec="seconds")
            moves.append({"workload": name, "from": current, "to": new,
                          "precision": round(score, 3), "samples": samples})
        rebuilt = {"stage": new, "samples": samples,
                   "precision": round(score, 3),
                   "last_evaluated": now.isoformat(timespec="seconds"),
                   "moved_at": moved_at or None}
        rebuilt.update(probation_state)
        workloads[name] = rebuilt
        out[name] = {"stage": new, "precision": round(score, 3),
                     "samples": samples, "resolved": len(rows),
                     "unresolved": len(outcomes.pending(path, name))
                     if path else 0}
    _save_state(settings, state)
    try:
        from agentflow_loop import free_promotion_gate
        out["prescreen"] = free_promotion_gate.sweep(settings, now)
    except Exception as exc:                        # noqa: BLE001
        _log(settings, f"promotion gate sweep raised: {exc}")
    out["moves"] = moves
    if join_errors:
        out["join_errors"] = join_errors
    return out


# ---- review-triage: the verify-lane claim order --------------------------------


def _flagged_rows(settings) -> list:
    """[(prediction id, head sha)] for unresolved FLAG review-triage
    predictions - the reorder's demote set and the acted record's keys.
    Resolved predictions already spoke."""
    path = _outcomes_path(settings)
    out = []
    if path is None:
        return out
    try:
        for row in outcomes.pending(path, "review-triage"):
            if str(row.get("prediction") or "") == "FLAG":
                _r, _f, sha = _id_parts(row.get("id"))
                if sha:
                    out.append((str(row.get("id")), sha))
    except Exception:                                   # noqa: BLE001
        pass
    return out


def _flagged_shas(settings) -> set:
    """Head shas carrying an unresolved FLAG review-triage prediction - the
    set the claim order reads. Resolved predictions already spoke."""
    return {sha for _ident, sha in _flagged_rows(settings)}


def _record_actions(settings, flagged: list, moved: set, action: str) -> None:
    """Note (first-write-wins) that the lane's own ordering moved the queue
    rows behind `moved` shas - the acted.json evidence the quality join
    uses to keep a self-influenced outcome out of the provider's
    precision. Never raises: ordering must not fail over bookkeeping."""
    if not moved:
        return
    path = _outcomes_path(settings)
    for ident, sha in flagged:
        if sha not in moved:
            continue
        try:
            outcomes.record_action(path, id=ident, action=action)
        except Exception:                               # noqa: BLE001
            pass


def _repo_of(item) -> str:
    """The prescreen reorder's repo view over both claim-list shapes: dict
    request records and scan-candidate objects."""
    if isinstance(item, dict):
        return str(item.get("repo") or "")
    return str(getattr(item, "repo", "") or "")


def _review_triage_order(settings, items, sha_of) -> list:
    """review-triage's gated/autonomous behaviour on a verify-lane claim
    list. advisory - and any missing piece - passes the list through
    untouched."""
    if settings is None:
        return items
    stage = stage_for(settings, "review-triage")
    if stage == STAGES[0]:
        return items
    flagged = _flagged_rows(settings)
    if not flagged:
        return items
    flagged_shas = {sha for _ident, sha in flagged}
    clear = [i for i in items if sha_of(i) not in flagged_shas]
    tail = [i for i in items if sha_of(i) in flagged_shas]
    if stage == "gated":
        _record_actions(settings, flagged, {sha_of(i) for i in tail},
                        "reorder")
        return clear + tail
    # autonomous: each flagged sha sits out its first pass, then runs - the
    # defer file records the shas whose one sit-out is spent (a new push is a
    # new sha, so it sits out its own first pass on its own).
    deferred = _load_defer(settings)
    seen = {sha_of(i) for i in tail}
    fresh = seen - deferred                          # sit out now, recorded
    serve = seen & deferred                          # sit-out spent: run
    _save_defer(settings, (deferred | fresh) & flagged_shas)
    _record_actions(settings, flagged, seen, "defer")
    return clear + [i for i in tail if sha_of(i) in serve]


def claim_order(settings, items, sha_of, repo_of=None) -> list:
    """The free lane's ordering on a verify-lane claim list.

    gated: FLAG-predicted shas move to the back - deprioritised, never skipped
    or closed. autonomous: a FLAG defers this install's verify request for
    that head one pass (recorded under state_dir; a new push is a new sha and
    re-queues on its own). advisory - and any missing piece - passes the list
    through untouched. Then shadow-review's prescreen reorder runs over the
    already-ordered list (a failure returns it unchanged). precheck.review
    and the lane's own gates still decide everything downstream."""
    items = list(items)
    ordered = _review_triage_order(settings, items, sha_of)
    try:
        from agentflow_loop import free_prescreen
        return free_prescreen.reorder(settings, ordered, sha_of,
                                      repo_of or _repo_of)
    except Exception:                                   # noqa: BLE001
        return ordered


# ---- blocked-classify: the unknown record's free evidence ----------------------


def _latest_label(settings, repo: str, file: str) -> str | None:
    """The newest blocked-classify prediction for <repo>/<file>; ledger order
    is emit order, so the last match wins."""
    path = _outcomes_path(settings)
    if path is None:
        return None
    prefix = f"blocked-classify:{repo}/{file}:"
    label = None
    try:
        for row in outcomes.predictions(path, "blocked-classify"):
            if str(row.get("id") or "").startswith(prefix):
                label = str(row.get("prediction") or "") or label
    except Exception:                                   # noqa: BLE001
        pass
    return label


def unknown_hint(repo: str, file: str, settings=None) -> str | None:
    """blocked-classify gated+: the free label to ride as `free_hint` on the
    record_unknown record - evidence for the human deciding whether an
    unknown deserves a seed signature, never part of classify()."""
    settings = settings or _load_settings()
    if settings is None or stage_for(settings, "blocked-classify") == STAGES[0]:
        return None
    return _latest_label(settings, repo, file)


def handled_unknown(trigger: dict, death_inputs) -> tuple[dict, str] | None:
    """blocked-classify's autonomous stage: the free label *replaces* the paid
    model fallback's one-line diagnosis in unknown_signatures.jsonl - the
    `claude -p` call never fires for a death the free pass already labelled.
    Writes the same record with free_hint set (so the joiner never self-grades
    it; an unknown is still never auto-promoted into SIGNATURES) and returns
    headless.run's (result, raw) pair. None below autonomous, or no label."""
    settings = _load_settings()
    if settings is None or stage_for(settings, "blocked-classify") != "autonomous":
        return None
    repo = str(trigger.get("repo") or "")
    file = str(trigger.get("file") or Path(str(trigger.get("path") or "")).name)
    label = _latest_label(settings, repo, file)
    if not label:
        return None
    from agentflow_loop import death_classifier, headless
    log_tail, facts = death_inputs if death_inputs is not None else ("", {})
    death_classifier.record_unknown(
        headless._death_dir() / "unknown_signatures.jsonl",
        repo=repo, directive=file, diagnosis=label,
        log_tail=log_tail, facts=facts, free_hint=label)
    summary = f"death-classifier (free lane): {label}"
    return {"summary": summary,
            "status_change": {"status": "Blocked", "note": summary}}, \
           f"free ramp: free label {label} replaced the paid fallback diagnosis"


# ---- the CLI surface ------------------------------------------------------------


def status_trailer(settings) -> list:
    """One `ramp:` trailer line per known workload - `free status` appends them."""
    state = _load_state(settings)
    workloads = state.get("workloads") or {}
    return [f"ramp: {name} "
            f"{(workloads.get(name) or {}).get('stage') or 'advisory'}"
            for name in WORKLOADS]


def ramp_text(settings, now: datetime | None = None) -> str:
    """`agentflow free ramp`: per workload the stage, window precision,
    resolved/total samples and last move."""
    now = now or datetime.now()
    path = _outcomes_path(settings)
    cfg = ramp_cfg(settings)
    state = _load_state(settings)
    workloads = state.get("workloads") or {}
    from agentflow_loop import free_ramp_probation
    lines = [f"free ramp - {now.date().isoformat()}", "",
             f"{'workload':<16} {'stage':<10} {'precision':>9} {'samples':>10} "
             f"{'probation':>10}  last move"]
    for name in WORKLOADS:
        entry = workloads.get(name) or {}
        resolved = outcomes.resolved(path, name) if path else []
        total = len(outcomes.predictions(path, name)) if path else 0
        score, samples = precision(resolved, int(cfg["window"]))
        prec = f"{score:.2f}" if samples else "-"
        moved = str(entry.get("moved_at") or "-")
        probation = free_ramp_probation.probation_label(name, entry, cfg, now)
        lines.append(f"{name:<16} {str(entry.get('stage') or 'advisory'):<10} "
                     f"{prec:>9} {len(resolved):>5}/{total:<4} {probation:>10}  {moved}")
    return "\n".join(lines)


def outcome_main(settings, args) -> int:
    """`agentflow free outcome <workload> <id> <verdict> [--note ...]` - the
    manual rating seam eval-digest and mail-draft label through; appends the
    outcome row through the same writer every joiner uses."""
    workload = str(getattr(args, "workload", "") or "")
    verdict = str(getattr(args, "verdict", "") or "")
    ident = str(getattr(args, "id", "") or "")
    if workload not in WORKLOADS:
        print(f"unknown workload {workload!r} (known: {', '.join(WORKLOADS)})")
        return 2
    if verdict not in outcomes.VERDICTS:
        print(f"unknown verdict {verdict!r} (one of: {', '.join(outcomes.VERDICTS)})")
        return 2
    path = _outcomes_path(settings)
    rec = outcomes.record_outcome(
        path, workload=workload, id=ident, outcome=verdict,
        note=str(getattr(args, "note", "") or "") or None)
    if rec is None:
        print("outcome not recorded (state_dir unset or the ledger is unwritable)")
        return 1
    print(f"{workload} {ident}: {verdict}")
    return 0
