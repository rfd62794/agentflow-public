"""Core_Extract: agentflow_loop.config still hands out the schema core defines."""

import pytest

from agentflow_core.domain import config as core_config
from agentflow_loop import config


@pytest.mark.parametrize("name", [
    "ConfigError", "ClaudeAccount", "DevinAccount", "Limits", "Pulse", "Audit", "Pane",
    "Web", "Kill", "Context", "Settings", "PULSE_LEVELS", "PANE_KINDS",
])
def test_old_path_is_the_core_object(name):
    assert getattr(config, name) is getattr(core_config, name)
