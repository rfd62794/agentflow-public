"""Anchored queue/order block matching - queue-side shim.

The helpers are pure and live in agentflow_core.domain.block_anchor since
Core_Extract (layered migration step 1); re-exported here so order_file.py,
sandbox.py, eval_tasks.py and directive_lint_checks.py keep importing them
from this path unchanged.
"""

from __future__ import annotations

from agentflow_core.domain.block_anchor import (  # noqa: F401
    MAX_BLOCK_LINES, block_pattern, guard_span, is_marker_line,
)

__all__ = ["MAX_BLOCK_LINES", "block_pattern", "guard_span", "is_marker_line"]
