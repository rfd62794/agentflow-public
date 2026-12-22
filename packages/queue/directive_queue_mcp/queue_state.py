"""The queue block's data shape (QueueState, parse, render) - queue-side shim.

Pure, so it lives in agentflow_core.domain.queue_state since Core_Extract
(layered migration step 1); every name is re-exported here unchanged.
"""

from __future__ import annotations

from agentflow_core.domain.queue_state import (  # noqa: F401
    _BLOCK_RE, _ROW_RE, END, MODEL_RE, START, QueueState, parse, render,
)

__all__ = ["END", "MODEL_RE", "START", "QueueState", "parse", "render"]
