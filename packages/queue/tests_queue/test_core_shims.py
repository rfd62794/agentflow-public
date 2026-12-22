"""Core_Extract: every old directive_queue_mcp path still hands out the core object.

A shim that re-defined a name instead of re-exporting it would drift silently;
identity (`is`) pins that each moved name is the one core defines.
"""

import pytest

from agentflow_core.domain import block_anchor as core_anchor
from agentflow_core.domain import gates as core_gates
from agentflow_core.domain import identity_rules
from agentflow_core.domain import queue_block as core_qb
from agentflow_core.domain import queue_state as core_state
from agentflow_core.domain import subtasks as core_subtasks
from directive_queue_mcp import (
    block_anchor, gates, identity, priority, queue_block, queue_state, subtasks,
)

SAME = [
    (queue_block, core_qb, ["QueueState", "TransitionError", "parse", "render", "splice",
                            "check_fields", "legacy_bucket", "STATUSES", "ASSIGNEES",
                            "HUMAN_ACTORS", "DELEGATE_ACTORS", "DISPATCH_ACTORS", "HOST_SCOPED",
                            "SELF_CLAIMING", "INSTALL_SUFFIXES", "POLICY_ACTOR", "AUTO_RETRY_ACTOR",
                            "AUTO_RETRY_MARKER", "START", "END", "MODEL_RE", "block_pattern",
                            "guard_span", "is_marker_line", "MAX_BLOCK_LINES", "_auto_retry",
                            "_policy_approval", "_SUBTASK_RE", "_LOG_TS_RE", "_BLOCK_RE"]),
    (queue_state, core_state, ["QueueState", "parse", "render", "START", "END", "MODEL_RE"]),
    (block_anchor, core_anchor, ["block_pattern", "guard_span", "is_marker_line",
                                 "MAX_BLOCK_LINES"]),
    (subtasks, core_subtasks, ["SubtaskItem", "Subtasks", "parse", "check_off",
                               "declared_item", "_slugify", "_child_body"]),
    (gates, core_gates, ["held", "_dep_cycle"]),
    (identity, identity_rules, ["canonical"]),
]


@pytest.mark.parametrize("shim,core,name",
                         [(s, c, n) for s, c, names in SAME for n in names])
def test_old_path_is_the_core_object(shim, core, name):
    assert getattr(shim, name) is getattr(core, name)


def test_priority_bands_are_the_queue_blocks_bands():
    assert priority.BANDS is core_qb.PRIORITY_BANDS


def test_wrappers_keep_their_queue_side_defaults():
    # The four functions that gained an injected seam in core keep the old call
    # shape here: delegates / seams / verify+actors are supplied queue-side.
    assert queue_block.check_transition is not core_qb.check_transition
    assert queue_block.apply is not core_qb.apply
    assert gates.unmet is not core_gates.unmet
    assert identity.verdict is not identity_rules.verdict
    assert callable(subtasks.materialize) and callable(gates.default_seams)
