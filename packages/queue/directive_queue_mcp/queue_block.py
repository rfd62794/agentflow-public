"""
The machine-managed queue block inside a directive file - queue-side shim.

The rules (statuses, actors, transitions, apply/splice) are pure and live in
agentflow_core.domain.queue_block since Core_Extract (layered migration step 1);
every name is re-exported here so `qb.<name>` keeps working for every caller.
The one piece that reads config stays here: delegate_actors(), which the two
wrappers below hand to core as `delegates` so the old call shapes are unchanged.
"""

from __future__ import annotations

from agentflow_core.domain import queue_block as _core
from agentflow_core.domain.queue_block import (  # noqa: F401
    _ALLOWED, _BLOCK_RE, _DONE_WORDS, _HUMAN_ONLY, _LOG_TS_RE, _POLICY_RE, _REFUSAL_MARKERS,
    _REQUEUE_RE, _SUBTASK_RE, ASSIGNEES, AUTO_RETRY_ACTOR, AUTO_RETRY_MARKER, DELEGATE_ACTORS,
    DIRECTION_ANSWERED_PREFIX, DISPATCH_ACTORS, END, ESCALATION_ACTOR, EXECUTE_ON, HOST_SCOPED,
    HUMAN_ACTORS, HUMAN_SCOPED_SUFFIXES, INSTALL_SUFFIXES,
    INTERACTIVE_CLAIM_DEVIN,
    INTERACTIVE_CLAIM_PREFIX, MAX_BLOCK_LINES, MODEL_RE, OVERSEER_ACTORS,
    POLICY_ACTOR, PRIORITY_BANDS, REQUEUE_COOLDOWN_MINUTES, SELF_CLAIMING, START, STATUSES,
    CORE_ACTOR, core_edge_ok, merge_gate_note_ok,
    QueueState, TransitionError, _auto_retry, _delegate_requeue_check, _direction_answered,
    _policy_approval,
    block_pattern, check_fields, guard_span, interactive_claimed, is_marker_line, legacy_bucket, parse, render, splice,
)


def delegate_actors() -> frozenset[str]:
    """DELEGATE_ACTORS plus the install's [queue] delegates (config.delegate_actors),
    read per call; lazy import because config imports this module. Reached only
    after a caller vouched `delegated`, so a human or tick write never reads it."""
    from directive_queue_mcp import config
    return config.delegate_actors()


def _delegates() -> frozenset[str]:
    # Resolved through the module global at call time, not bound at import.
    return delegate_actors()


def check_transition(current: str | None, new: str, actor: str, **kwargs) -> None:
    """agentflow_core.domain.queue_block.check_transition with this install's delegates."""
    _core.check_transition(current, new, actor, delegates=_delegates, **kwargs)


def apply(text: str, new_status: str, actor: str, now: str, **kwargs) -> str:
    """agentflow_core.domain.queue_block.apply with this install's delegates."""
    return _core.apply(text, new_status, actor, now, delegates=_delegates, **kwargs)
