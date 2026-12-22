"""backlog_policy.yaml's boundary schema (docs/superpowers/specs/2026-09-27-boundary-schemas.md):
the live file's shape validates through PolicyDocument and load_policy, and the
checked-in JSON schema matches model_json_schema() byte-for-byte (the drift test -
the Go setup tool and the planned TUI read the file, not the Python model).
"""

import json
from pathlib import Path

from agentflow_loop import backlog
from agentflow_loop.policy_schema import PolicyDocument

# The live Portfolio backlog_policy.yaml's top-level shape as read on 2026-09-27,
# pasted into Boundary_Schemas_1_Config_Policy_Directive.md verbatim - every top-level
# key in the live file's order, trimmed only in the lists' lengths, not their per-entry
# field shape.
LIVE_POLICY = """\
budget:
  max_auto_dispatch_per_day: 12
  max_open_auto_runs: 2
  min_minutes_between_dispatch: 20

circuit_breaker:
  consecutive_failures_before_pause: 3
  pause_hours: 12

quality:
  floor: {failed: 0, skipped: 0}
  coverage:
    default: 60
    AgentFlow: 80
    RFD_Memory_MCP: 80
  measure_every_days: 7
  checks:
    AgentFlow:
      suite: "uv run pytest -q"
      coverage: "uv run --with pytest-cov pytest -q --cov=packages --cov-report=json:.coverage.json"
    Portfolio:
      suite: "uv run --no-project --python 3.12 --with pytest --with pyyaml pytest -q"

repos:
  - AgentFlow
  - RFD_Memory_MCP
  - Portfolio

authorised:
  - kind: broken-import
    repos: [AgentFlow, RFD_Memory_MCP, RFDGameStudio, Portfolio]
    max_files: 4
    template: fix-import.md
    why: "A module that raises on import is unambiguously broken."

  - kind: missing-direction
    repos: [AgentFlow, RFD_Memory_MCP, Portfolio]
    max_files: 2
    assigned_to: robert
    why: "Six short questions decide how much of Robert's week a repo may have."

  - kind: missing-readme
    repos: [RFDGameStudio, Portfolio]
    max_files: 1
    template: write-readme.md
    why: "A package with no README."

subtask:
  kinds: [tests, docs, fix]
"""


def test_policy_document_validates_the_live_shape(tmp_path):
    path = tmp_path / "policy.yaml"
    path.write_text(LIVE_POLICY, encoding="utf-8")
    pol = backlog.load_policy(path)
    assert pol.load_error is None
    assert pol.subtask == ("tests", "docs", "fix")
    assert pol.max_per_day == 12
    # The existing Finding/entry_for machinery is exercised unchanged, proving
    # callers still work against the model-validated Policy.
    finding = backlog.Finding(kind="missing-readme", repo="Portfolio", key="x", title="t")
    assert pol.entry_for(finding) is not None


def test_backlog_policy_schema_matches_generated():
    generated = json.dumps(PolicyDocument.model_json_schema(), indent=2, sort_keys=True) + "\n"
    checked_in = Path(__file__).resolve().parents[3] / "docs" / "schemas" / "backlog-policy.schema.json"
    assert checked_in.read_text(encoding="utf-8") == generated, (
        "docs/schemas/backlog-policy.schema.json is stale - regenerate it: "
        "uv run python .devin-scratch/generate_boundary_schemas.py "
        "(then add a trailing newline)")
