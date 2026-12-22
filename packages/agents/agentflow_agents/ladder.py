"""Cheap-first lane ladder for the specialists: try the cheapest configured
lane, check the output contract, and step up a lane only when the cheaper
answer fails it.

`[agents] ladder` in agentflow.toml names, per specialist, the lanes to try in
order (cheapest first), with `default` covering every specialist that has no
row of its own:

    [agents.ladder]
    default  = ["free", "cheap"]          # every cheap/free specialist
    verifier = ["free", "cheap", "strong"]

With no ladder configured a specialist runs exactly as before: one rung, its
own `model` lane. `default` never reaches a `strong` specialist (builder) - a
strong agent only gets a ladder through its own named row, so a default can
never route strong work down to a cheaper model by accident.

A rung that does not resolve (lane unconfigured, model refused by the
registry, free lane without providers) is skipped with its reason; a rung that
resolves but fails - a model error, a timeout, or an answer that breaks the
contract (empty note, a verifier_json with no PASS/FLAG) - is recorded and the
next rung runs. A free-lane guard refusal (protected repo, deny terms) skips
any remaining free rung but keeps climbing to the paid lanes: the guard only
protects outside free providers. Every rung failing is one RunnerError naming each rung, so the
caller's existing fail-closed handling is unchanged.

Each attempt can be written to the lane record (agentflow_agents.lane_records)
- the clean input/output/pass-fail trail the eval ladder and a later
per-lane fine-tune read. Recording is the caller's choice (a `recorder`);
run() itself writes nothing.
"""

from __future__ import annotations

import dataclasses
import time
import uuid
from collections.abc import Callable
from typing import NamedTuple

from agentflow_agents import contract_retry, runner
from agentflow_agents.registry import LANES, Definition
from agentflow_agents.runner import RunnerError

# The model lanes a ladder may name, cheapest first. "deterministic" is a
# command, not a model, so it is never a rung - a deterministic specialist
# has nothing to climb.
MODEL_LANES = tuple(lane for lane in LANES if lane != "deterministic")


class Rungs(list):
    """The resolved rungs, carrying the skip reasons of the ones that did not
    resolve so a caller can record why a cheaper rung never ran."""

    def __init__(self, *args, skipped: list[str] | None = None):
        super().__init__(*args)
        # Per instance: a class-level list would be shared by every Rungs.
        self.skipped: list[str] = list(skipped) if skipped is not None else []


class Rung(NamedTuple):
    lane: str
    spec: str                      # what the rung resolved to, for the record
    call_model: Callable[[str], str]
    free: bool = False             # the spec is an `[agents] free_pools` provider
    # runner.run's contract re-ask seam ([agents] contract_retry, native free
    # lane only); None runs the rung as one call
    retry_contract: Callable | None = None


def configured(settings, definition: Definition) -> list[str]:
    """The lanes `definition` climbs, cheapest first. RunnerError on a
    malformed ladder (unknown lane, out of order, repeated) - a typo must not
    silently change which model does the work."""
    if definition.model_lane == "deterministic":
        return ["deterministic"]
    table = (getattr(settings, "agents", None) or {}).get("ladder") or {}
    if not isinstance(table, dict):
        raise RunnerError("[agents] ladder must be a table of specialist -> [lanes]")
    rows = table.get(definition.name)
    named = rows is not None
    if not named and definition.model_lane != "strong":
        rows = table.get("default")
    if rows is None:
        return [definition.model_lane]
    if isinstance(rows, str):
        rows = [rows]
    lanes = [str(lane).strip().lower() for lane in rows]
    if not named and definition.model_lane not in lanes:
        # `default` only reaches a specialist whose own lane is on the row, so
        # a default can never move a free-lane specialist onto paid lanes.
        return [definition.model_lane]
    if not lanes:
        raise RunnerError(f"[agents] ladder for {definition.name!r} is empty")
    for lane in lanes:
        if lane not in MODEL_LANES:
            raise RunnerError(f"[agents] ladder for {definition.name!r}: {lane!r} is not a "
                              f"model lane ({list(MODEL_LANES)})")
    order = [MODEL_LANES.index(lane) for lane in lanes]
    if order != sorted(set(order)):
        raise RunnerError(f"[agents] ladder for {definition.name!r} must climb cheapest "
                          f"first with no repeats ({' < '.join(MODEL_LANES)}): {lanes}")
    return lanes


def spec_label(settings, lane: str) -> str:
    """A best-effort name for what a lane runs, for the record only - never
    used to route. The free lane with native providers names them; otherwise
    the [agents] spec, or the devin harness."""
    agents = getattr(settings, "agents", None) or {}
    if lane == "free":
        providers = (getattr(settings, "free", None) or {}).get("providers")
        if providers:
            return "free:" + ",".join(str(p) for p in providers)
    try:
        if runner.agents_harness(settings) == "devin":
            return "devin-harness"
    except RunnerError:
        pass
    return str(agents.get(lane) or f"{lane}:unconfigured")


def resolve(settings, definition: Definition, *,
            call_model_for=runner.call_model_for) -> tuple[Rungs, list[str]]:
    """Every rung of the ladder that resolves, plus the skip reasons for the
    ones that do not. RunnerError when none resolves - the same fail-closed
    surface a single unconfigured lane always had."""
    lanes = configured(settings, definition)
    if len(lanes) == 1:
        # One rung (no ladder): resolve exactly as before, refusal text and all.
        call = call_model_for(settings, dataclasses.replace(definition, model_lane=lanes[0]))
        seam = contract_retry.seam_for(settings, definition, lanes[0])
        return Rungs([Rung(lanes[0], spec_label(settings, lanes[0]), call,
                           retry_contract=seam)]), []
    rungs = Rungs()
    skipped: list[str] = []
    rungs.skipped = skipped
    free = runner.free_specs(settings)
    for lane in lanes:
        rung_def = dataclasses.replace(definition, model_lane=lane)
        try:
            call = call_model_for(settings, rung_def)
        except RunnerError as exc:
            skipped.append(f"{lane}: {exc}")
            continue
        spec = spec_label(settings, lane)
        if any(r.spec == spec for r in rungs):
            # Same model as a cheaper rung (the devin harness, or two lanes
            # mapped to one spec): climbing would only re-ask it.
            skipped.append(f"{lane}: same model as a cheaper rung ({spec})")
            continue
        seam = contract_retry.seam_for(settings, definition, lane)
        rungs.append(Rung(lane, spec, call, free=spec in free, retry_contract=seam))
    if not rungs:
        raise RunnerError(f"{definition.name}: no ladder rung resolves ("
                          + "; ".join(skipped) + ")")
    return rungs, skipped


def _free_guard_refused(exc: BaseException | None) -> bool:
    """A guard refusal (the free lane's egress guard: protected repo, deny
    terms) says the text must not go to an outside free provider - not that
    the model was too weak, and not that it cannot go to the specialist's own
    paid lanes. So every remaining free rung is skipped - the free lane, and any
    other lane whose spec is an `[agents] free_pools` provider - and the climb
    goes on to the non-free rungs."""
    return exc is not None and type(exc).__name__ == "FreeCallRefused"


def run(definition: Definition, task_text: str, rungs: list[Rung], *,
        cwd=None, recorder=None, context: dict | None = None,
        budget_refused=None, result: dict | None = None,
        clock=time.monotonic) -> str:
    """The first rung's answer that passes the definition's contract.

    `recorder(record_dict)` - when given - receives one dict per attempt:
    id, agent, lane, spec, rung index, ok, error, seconds, the prompt, the
    raw answer and the validated note. A recorder failure never fails the run.

    `budget_refused()` is asked again before every step up (the caller
    already asked before the first rung); a refusal stops the climb.
    `result`, when given, is filled with the winning attempt's id, lane, spec
    and rung so the caller can cite the record a later grade joins on.

    With a single rung the original exception propagates unchanged - no
    ladder configured behaves exactly as runner.run did."""
    if not rungs:
        raise RunnerError(f"{definition.name}: no ladder rungs to run")
    single = len(rungs) == 1
    failures: list[str] = []
    free_refused = False
    for index, rung in enumerate(rungs):
        if free_refused and (rung.lane == "free" or rung.free):
            failures.append(f"{rung.lane} ({rung.spec}): skipped - the free lane's "
                            "guard refused this prompt")
            continue
        if index > 0 and budget_refused is not None:
            refused = budget_refused()
            if refused:
                failures.append(f"{rung.lane}: budget refused: {refused}")
                break
        rung_def = dataclasses.replace(definition, model_lane=rung.lane)
        seen: dict = {}

        def call(prompt, _call=rung.call_model, _seen=seen):
            _seen["prompt"] = prompt
            answer = _call(prompt)
            _seen["answer"] = answer
            return answer

        started = clock()
        attempt_id = uuid.uuid4().hex
        note, error, raised = None, None, None
        try:
            note = runner.run(rung_def, task_text, call_model=call, cwd=cwd,
                              retry_contract=rung.retry_contract)
        except RunnerError as exc:
            error, raised = str(exc), exc
        except Exception as exc:          # a transport bug is a failed rung, not a crash
            error, raised = f"{type(exc).__name__}: {exc}", exc
        if recorder is not None:
            try:
                recorder({
                    "id": attempt_id, "agent": definition.name, "contract": definition.output,
                    "home_lane": definition.model_lane, "lane": rung.lane,
                    "spec": rung.spec, "rung": index, "rungs": len(rungs),
                    "ok": note is not None, "error": error,
                    "seconds": round(max(0.0, clock() - started), 3),
                    "prompt": seen.get("prompt"), "answer": seen.get("answer"),
                    "note": note, "context": dict(context or {}),
                })
            except Exception:
                pass
        if note is not None:
            if result is not None:
                result.update(id=attempt_id, lane=rung.lane, spec=rung.spec, rung=index)
            return note
        if single:
            raise raised
        failures.append(f"{rung.lane} ({rung.spec}): {error}")
        if _free_guard_refused(raised):
            free_refused = True
    raise RunnerError(f"{definition.name}: every ladder rung failed - " + "; ".join(failures))
