"""The daily free-capacity fill (Smart Inventory §3.4).

One pass over today's pending work, in the directive's order:

    1. specialists   - the existing specialist pass (a seam; self-capped)
    2. reviews       - second opinions on Review-item diffs
    3. classify      - death-cause labels, lint triage
    4. drafts        - commit messages and PR descriptions
    5. evals         - eval sweeps, ONLY once real work for the day is served

Every item is one model ask through the caller's `ask` seam (client.ask in
production, a spy in tests), so the provider cap, pacing and exhaustion all
apply the same way real work does. A pass stops when every provider's gate
refuses. Results are advisory notes under `<state_dir>/free/served/` -
nothing here writes a queue status, a branch or a merge.

Served bookkeeping lives in `<state_dir>/free/fill.json`
({"day", "served": {key: iso}}): a served key is never asked twice, even a
failed ask is done, so a broken provider cannot retry-storm.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_free import scorecard

STATE_FILE = "fill.json"

#: §3.4's order - real work first, eval sweeps absorb what is left.
STAGES = ("specialists", "reviews", "classify", "drafts", "evals")

#: The stage kinds map to inventory pick kinds; eval items carry their own.
_EVAL_PROMPT = (
    "You are working a repo task. Produce a unified diff patch that resolves "
    "the task - diff --git headers and +/- lines only.\n\nTask:\n{directive}")


class Seams(SimpleNamespace):
    """Everything machine- or model-touching, injected:

    specialists   - callable(): the existing specialist pass (runs once per
                    fill; it is self-capped and self-deduped)
    items         - callable(stage) -> [item dicts]; each item carries a
                    stable "key" and a "kind"; eval items also carry "model",
                    "directive" and "reference"
    ask           - callable(kind, prompt, item) -> (ok, text, meta);
                    default: client.ask over the lane config
    store         - callable(stage, item, ok, text, meta); default: an
                    advisory note under <state_dir>/free/served/
    eval_trial    - callable(item) -> "pass" | "fail" | None; the harness
                    path (None = quota spent or error -> stop the stage)
    eval_sweep    - callable(items) -> iterable of served keys; the
                    detached-adapter path (one spawn per model per day)
    all_gated     - callable() -> bool; default: budget.gate refuses every
                    configured provider
    reference_grade - callable(answer, reference) -> bool; default: the
                    patch-overlap check below
    """

    def __init__(self, **kw):
        super().__init__(specialists=None, items=lambda stage: [], ask=None,
                         store=None, eval_trial=None, eval_sweep=None,
                         all_gated=None, reference_grade=None, **kw)


def _load(state_dir) -> dict:
    try:
        data = json.loads((Path(state_dir) / "free" / STATE_FILE).read_text(
            encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    if not isinstance(data.get("served"), dict):
        data["served"] = {}
    data.setdefault("day", "")
    return data


def _save(state_dir, state: dict) -> None:
    folder = Path(state_dir) / "free"
    folder.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(state, indent=2, sort_keys=True, default=str) + "\n")
    os.replace(tmp, folder / STATE_FILE)


def _key(stage: str, item: dict) -> str:
    return str(item.get("key") or f"{stage}:{json.dumps(item, sort_keys=True, default=str)[:80]}")


def _safe(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", str(text))[:60].strip("-")


def _store_default(state_dir, now: datetime, stage: str, item: dict,
                   ok: bool, text: str, meta: dict) -> None:
    if state_dir is None:
        return
    folder = Path(state_dir) / "free" / "served"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{now:%Y-%m-%d}-{stage}-{_safe(_key(stage, item))}.md"
    model = (meta or {}).get("model") or "-"
    path.write_text(f"# {stage}: {_key(stage, item)} ({now.isoformat()}) "
                    f"- advisory, free lane, model {model}\n\n"
                    f"{text}\n", encoding="utf-8")


def _patch_overlap(answer: str, reference: str) -> bool:
    """Fallback eval grading: the model's answer must name every file the
    reference patch touches and cover most of its added lines. Deliberately
    strict on files, loose on line order - advisory signal, not a merge gate."""
    ref_files = set(re.findall(r"^\+\+\+\s+[ab]/(\S+)", reference or "", re.M))
    if not ref_files:
        return False
    if not all(f in (answer or "") for f in ref_files):
        return False
    added = {ln[1:].strip() for ln in reference.splitlines()
             if ln.startswith("+") and not ln.startswith("+++")}
    if not added:
        return True
    hits = sum(1 for ln in answer.splitlines()
               if ln.lstrip("+").strip() in added)
    return hits / len(added) >= 0.6


def _ask(seams, lane_cfg, settings, kind: str, prompt: str, item: dict):
    if seams.ask is not None:
        return seams.ask(kind, prompt, item)
    from agentflow_free import client
    return client.ask(lane_cfg, prompt, kind=kind, settings=settings,
                      repo=(item or {}).get("repo"))


def _all_gated(seams, lane_cfg, settings) -> bool:
    if seams.all_gated is not None:
        return bool(seams.all_gated())
    providers = lane_cfg.get("providers") or []
    if isinstance(providers, str):
        providers = [providers]
    if not providers:
        return True
    from agentflow_free import budget
    for provider in providers:
        try:
            if budget.gate(settings, provider)[0]:
                return False
        except Exception:                               # noqa: BLE001
            continue
    return True


def daily_fill(settings, now: datetime | None = None, seams=None) -> dict:
    """One fill pass. Returns {"served": {stage: n}, "stopped": why|None,
    "remaining": {stage: n}}. Never raises: a bad seam or a dead provider is
    a skipped item, not a dead beat."""
    now = now or datetime.now()
    seams = seams or Seams()
    lane_cfg = getattr(settings, "free", None) or {}
    state_dir = getattr(settings, "state_dir", None)
    state = _load(state_dir)
    today = now.date().isoformat()
    if state["day"] != today:
        state["day"], state["served"] = today, {}
    out = {"served": {s: 0 for s in STAGES}, "stopped": None, "remaining": {}}
    pending_by_stage: dict[str, list] = {}

    for stage in STAGES:
        try:
            items = list(seams.items(stage) or [])
        except Exception:                               # noqa: BLE001
            items = []
        pending_by_stage[stage] = [i for i in items
                                   if _key(stage, i) not in state["served"]]

        if stage == "specialists":
            # Stage 1 is the existing pass: one callable, self-capped and
            # self-deduped - the fill only fixes its place in the order.
            if seams.specialists is not None and pending_by_stage[stage] != []:
                try:
                    seams.specialists()
                except Exception:                       # noqa: BLE001
                    pass
                out["served"]["specialists"] = len(pending_by_stage[stage]) or 1
                for i in pending_by_stage[stage]:
                    state["served"][_key(stage, i)] = now.isoformat(timespec="seconds")
            elif seams.specialists is not None:
                try:
                    seams.specialists()
                except Exception:                       # noqa: BLE001
                    pass
                out["served"]["specialists"] = 0
            continue

        if stage == "evals":
            # Evals run only once the day's real work is all served - counted
            # against state["served"], not the pre-serve pending snapshots.
            earlier_pending = sum(
                1 for s in STAGES[:4] for i in (pending_by_stage.get(s) or [])
                if _key(s, i) not in state["served"])
            if earlier_pending:
                out["remaining"]["evals"] = len(pending_by_stage["evals"])
                break

        for item in pending_by_stage[stage]:
            if _all_gated(seams, lane_cfg, settings):
                out["stopped"] = "all free providers at their cap"
                out["remaining"][stage] = len(pending_by_stage[stage]) - out["served"][stage]
                _save(state_dir, state)
                return out
            key = _key(stage, item)
            limits_event = False
            if stage == "evals":
                if seams.eval_sweep is not None:
                    try:
                        launched = set(seams.eval_sweep(pending_by_stage[stage]) or [])
                    except Exception:                   # noqa: BLE001
                        launched = set()
                    for it in pending_by_stage[stage]:
                        if _key(stage, it) in launched:
                            state["served"][_key(stage, it)] = \
                                now.isoformat(timespec="seconds")
                            out["served"]["evals"] += 1
                    _save(state_dir, state)
                    break
                if seams.eval_trial is not None:
                    try:
                        result = seams.eval_trial(item)
                    except Exception:                   # noqa: BLE001
                        result = None
                    if result is None:
                        out["stopped"] = "eval quota spent"
                        _save(state_dir, state)
                        return out
                    scorecard.note(state_dir, str(item.get("model") or ""),
                                   result == "pass", now)
                    ok, text, meta = True, f"eval {result}", {"model": item.get("model")}
                else:
                    prompt = _EVAL_PROMPT.format(
                        directive=str(item.get("directive") or item.get("prompt") or ""))
                    ok, text, meta = _ask(seams, lane_cfg, settings,
                                          "eval", prompt, item)
                    limits_event = bool((meta or {}).get("limits_event"))
                    passed = False
                    if ok:
                        grader = seams.reference_grade or _patch_overlap
                        try:
                            passed = bool(grader(text, str(item.get("reference") or "")))
                        except Exception:               # noqa: BLE001
                            passed = False
                    if not limits_event:
                        scorecard.note(state_dir, str(item.get("model")
                                                            or (meta or {}).get("model") or ""),
                                       passed, now)
            else:
                try:
                    ok, text, meta = _ask(seams, lane_cfg, settings,
                                          str(item.get("kind") or stage),
                                          str(item.get("prompt") or ""), item)
                except Exception as exc:                # noqa: BLE001
                    ok, text, meta = False, f"ask raised: {exc}", {}
            if stage != "evals" or seams.eval_trial is None:
                if not (stage == "evals" and limits_event):
                    try:
                        (seams.store or (lambda s, i, o, t, m: _store_default(
                            state_dir, now, s, i, o, t, m)))(stage, item, ok, text, meta)
                    except Exception:                   # noqa: BLE001
                        pass
            state["served"][key] = now.isoformat(timespec="seconds")
            out["served"][stage] += 1
            _save(state_dir, state)
            if _all_gated(seams, lane_cfg, settings):
                out["stopped"] = "all free providers at their cap"
                out["remaining"][stage] = (len(pending_by_stage[stage])
                                           - out["served"][stage])
                _save(state_dir, state)
                return out

    for stage in STAGES:
        if stage not in out["served"]:
            out["served"][stage] = 0
    _save(state_dir, state)
    return out
