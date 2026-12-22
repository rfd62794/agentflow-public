"""Pydantic models of the two model-lane output contracts (runner.run).

`verifier_json` and `markdown_note` as data, so a contract failure comes back
as a pydantic validation error that can be shown to the model on a re-ask
(agentflow_agents.contract_retry). The models accept exactly what runner.run
accepts - the tests hold the two to the same verdict on every fixture - and
the note a passing answer renders is still runner's own rendering (`render`),
so turning the retry on never changes a note's text.

The contracts themselves live in runner.run; nothing here loosens or tightens
them.
"""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from agentflow_agents import runner
from agentflow_agents.runner import RunnerError

__all__ = ["MarkdownNote", "VerifierAnswer", "MODELS", "ValidationError",
           "parse", "payload", "render"]


class VerifierAnswer(BaseModel):
    """One JSON object {verdict: PASS|FLAG, explanation, issues[]}.

    Same coercions as runner._verdict_note: the verdict is stripped and
    upper-cased, a missing or null explanation is empty (and so refused),
    `issues` may be absent but never null or a non-list. Extra keys pass."""

    model_config = ConfigDict(extra="allow")

    verdict: str
    explanation: str = Field("", validate_default=True)
    issues: list[Any] = []

    @field_validator("verdict", mode="before")
    @classmethod
    def _verdict(cls, value):
        verdict = str(value or "").strip().upper()
        if verdict not in ("PASS", "FLAG"):
            raise ValueError(f"verifier_json verdict must be PASS or FLAG, got {value!r}")
        return verdict

    @field_validator("explanation", mode="before")
    @classmethod
    def _explanation(cls, value):
        text = str(value or "").strip()
        if not text:
            raise ValueError("verifier_json requires a non-empty explanation")
        return text


class MarkdownNote(BaseModel):
    """Non-empty text, nothing more."""

    text: str

    @field_validator("text", mode="before")
    @classmethod
    def _text(cls, value):
        text = str(value or "").strip()
        if not text:
            raise ValueError("markdown_note produced empty output")
        return text


MODELS: dict[str, type[BaseModel]] = {
    "verifier_json": VerifierAnswer,
    "markdown_note": MarkdownNote,
}


def payload(contract: str, answer: str) -> str:
    """The JSON text the contract's model validates for a raw `answer`.

    verifier_json: the first decodable JSON object in the answer - runner's own
    scan (`_json_object`), so prose or a code fence around the object is
    accepted exactly as runner accepts it - or the raw text when there is none,
    which then fails as invalid JSON. markdown_note: the answer wrapped as
    {"text": ...}; the model never has to write JSON for a note."""
    if contract == "markdown_note":
        return json.dumps({"text": answer or ""})
    data = runner._json_object(answer or "")
    return json.dumps(data) if data is not None else (answer or "")


def parse(contract: str, answer: str) -> BaseModel:
    """The validated model for `answer`, or pydantic.ValidationError."""
    return MODELS[contract].model_validate_json(payload(contract, answer))


def render(contract: str, answer: str) -> str:
    """The note runner.run would return for `answer` - runner's own checks and
    rendering, so a note is byte-identical with or without the retry.
    RunnerError when the answer breaks the contract."""
    if contract == "markdown_note":
        text = (answer or "").strip()
        if not text:
            raise RunnerError("markdown_note produced empty output")
        return text
    if contract == "verifier_json":
        return runner._verdict_note(answer or "")
    raise RunnerError(f"no runner for output contract {contract!r}")
