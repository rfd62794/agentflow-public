"""Pydantic models for backlog_policy.yaml (Portfolio owns the file; AgentFlow only reads
it). See docs/superpowers/specs/2026-09-27-boundary-schemas.md for the design this
implements. Writes strict, reads fail closed but LOUD (design rule 5) - this module never
widens what a malformed file authorises; it only makes the failure visible.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, field_validator


class AuthorisedEntry(BaseModel):
    """One row of `authorised:`. `extra="ignore"` because Robert hand-edits this file and a
    newer key (like `lane`, added after most entries were written) must not brick an older
    reader - the same reasoning as config.py's _validate_strict for agentflow.toml."""
    model_config = ConfigDict(extra="ignore")

    kind: str
    repos: tuple[str, ...] = ()
    # Scope the entry to named children (docs/children.json, `Repo/child-id`): the
    # entry matches only findings attributed to one of them. Without it the entry
    # authorises repo-level findings only.
    children: tuple[str, ...] | None = None
    max_files: int | None = None
    template: str | None = None
    why: str | None = None
    assigned_to: str | None = None
    lane: str | None = None


class QualityChecks(BaseModel):
    model_config = ConfigDict(extra="ignore")
    suite: str
    coverage: str | None = None


class QualityConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")
    floor: dict[str, int] = {}
    coverage: dict[str, int] = {}
    measure_every_days: int = 7
    checks: dict[str, QualityChecks] = {}


class BudgetConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")
    max_auto_dispatch_per_day: int = 12
    max_open_auto_runs: int = 2
    min_minutes_between_dispatch: int = 20


class CircuitBreakerConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")
    consecutive_failures_before_pause: int = 3
    pause_hours: int = 12


class PolicyDocument(BaseModel):
    """The whole file. `extra="ignore"` at the top level too: this is a hand-edited YAML
    file with comment-only sections and may grow a new top-level key (as `subtask` itself
    did on 2026-09-27) before the model is updated for it."""
    model_config = ConfigDict(extra="ignore")

    schema_version: int = 1
    budget: BudgetConfig = BudgetConfig()
    circuit_breaker: CircuitBreakerConfig = CircuitBreakerConfig()
    quality: QualityConfig = QualityConfig()
    repos: tuple[str, ...] = ()
    authorised: tuple[AuthorisedEntry, ...] = ()
    subtask: tuple[str, ...] = ()

    @field_validator("subtask", mode="before")
    @classmethod
    def _normalise_subtask(cls, value):
        # Two shapes in the wild: `subtask: {kinds: [...]}` (current live file, line 242-243)
        # and a bare `subtask: [...]` list. Anything else -> (), same as backlog.py's current
        # hand-rolled check (backlog.py:128-130) before this directive.
        if isinstance(value, dict):
            value = value.get("kinds")
        if isinstance(value, (list, tuple)):
            return tuple(str(k) for k in value)
        return ()
