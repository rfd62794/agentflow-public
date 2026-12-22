"""Output-contract re-ask for single native free-lane calls (opt-in).

`[agents] contract_retry = N` (default 0 = off, today's behaviour): when a
native free-lane answer breaks its output contract (no JSON object, a verdict
other than PASS/FLAG, an empty note), the same rung is asked again - at most N
times - with the validation error appended, before the ladder
(agentflow_agents.ladder) pays for the next lane. The ladder sees only the
rung's final pass or fail.

The engine is plain pydantic (agentflow_agents.contract_models) and one loop:
no extra package. Every attempt - retries included - goes through the rung's
own `call_model`; on the native free lane that is free_persona_call.call_for's,
so each one passes free_egress's scrub and guard(), writes its usage row
through client.ask, and counts against the quotas like any call. Nothing here
builds an HTTP client or reads an API key.

Not retried here: a transport failure (402, 429, a limits refusal) or a guard
refusal - those raise out of `call_model` and end the rung exactly as before.
Paid lanes (`claude -p`, devin) and a free spec run through `claude -p` never
get a seam: only client.ask writes the per-attempt usage row the rule needs.

Instructor was trialled as the engine and measured no better than this loop
(docs/notes/2026-12-13-instructor-contract-trial.md).
"""

from __future__ import annotations

from typing import Callable

from agentflow_agents import contract_models
from agentflow_agents.runner import RunnerError

KEY = "contract_retry"
MAX_RETRIES = 3          # a ceiling on spend per rung, not a target
_ANSWER_CAP = 4000       # previous-answer text replayed in a re-ask

Seam = Callable[[object, str, Callable[[str], str]], str]


def retries(settings) -> int:
    """`[agents] contract_retry` as an int (config.load hands it over as a
    string). RunnerError on anything but 0..MAX_RETRIES - a typo must not
    silently spend, or silently stop spending."""
    raw = (getattr(settings, "agents", None) or {}).get(KEY)
    if raw in (None, ""):
        return 0
    try:
        count = int(str(raw).strip())
    except ValueError:
        raise RunnerError(f"[agents] {KEY} must be a whole number, got {raw!r}") from None
    if not 0 <= count <= MAX_RETRIES:
        raise RunnerError(f"[agents] {KEY} must be 0..{MAX_RETRIES}, got {count}")
    return count


def status(settings) -> str:
    """One line for a status surface: off, on, or why it is not running."""
    try:
        count = retries(settings)
    except RunnerError as exc:
        return str(exc)
    if count == 0:
        return f"[agents] {KEY} = 0 (off)"
    return f"[agents] {KEY} = {count}: on for native free-lane rungs"


def native_free(settings, lane: str) -> bool:
    """The rung runs through free_persona_call -> client.ask: the free lane
    with `[free] providers` configured (runner.call_model_for's own test)."""
    return lane == "free" and bool((getattr(settings, "free", None) or {}).get("providers"))


def seam_for(settings, definition, lane: str) -> Seam | None:
    """runner.run's seam for one ladder rung, or None - today's behaviour -
    when the key is 0, the rung is not a native free-lane rung, or the
    definition's output has no model. RunnerError on a malformed key."""
    count = retries(settings)
    if count == 0 or not native_free(settings, lane):
        return None
    if getattr(definition, "output", None) not in contract_models.MODELS:
        return None
    return reask_seam(count)


def _error_text(exc: Exception) -> str:
    """The validation error as shown to the model: pydantic's docs-link lines
    carry nothing for it."""
    text = str(exc or "")
    kept = [ln for ln in text.splitlines() if "errors.pydantic.dev" not in ln]
    return "\n".join(kept).strip() or text.strip()


def retry_prompt(prompt: str, previous: str, contract: str, error: str) -> str:
    """The re-ask: the original prompt, the previous answer (capped) and the
    validation error. Goes through call_model, so the free lane's guard
    scrubs all of it - an echoed token in the previous answer included."""
    shown = (previous or "")[:_ANSWER_CAP]
    return (f"{prompt}\n\n---\nYour previous answer did not meet the {contract} output "
            f"contract.\n\nPrevious answer:\n{shown}\n\nProblem:\n{error.strip()}\n\n"
            "Answer the original request again, following the output contract exactly.")


def reask_seam(count: int) -> Seam:
    """runner.run's `retry_contract` seam: validate with pydantic, re-ask the
    same `call_model` up to `count` times with the error. Exceptions from
    `call_model` (402, 429, a limits or guard refusal) propagate untouched,
    so the ladder's guard-refusal skip still sees them."""
    if not 0 <= count <= MAX_RETRIES:
        raise RunnerError(f"[agents] {KEY} must be 0..{MAX_RETRIES}, got {count}")

    def retry_contract(definition, prompt: str, call_model: Callable[[str], str]) -> str:
        contract = definition.output
        answer = call_model(prompt) or ""
        for attempt in range(count + 1):
            try:
                contract_models.parse(contract, answer)
            except contract_models.ValidationError as exc:
                if attempt == count:
                    break
                answer = call_model(retry_prompt(prompt, answer, contract,
                                                 _error_text(exc))) or ""
                continue
            return contract_models.render(contract, answer)
        try:
            return contract_models.render(contract, answer)   # runner's own error text
        except RunnerError as broken:
            if count == 0:
                raise
            raise RunnerError(f"{broken} (after {count} contract "
                              f"retr{'y' if count == 1 else 'ies'})") from None

    return retry_contract
