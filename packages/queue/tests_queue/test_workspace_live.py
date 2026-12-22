"""Opt-in live lane for directive_queue_mcp.workspace.

Runs the excluded-shape inventory, existing-work sweep and enrollment pass
over the install's real workspace (AGENTFLOW_WORKSPACE, default C:/Github)
and emits the committed artifacts under docs/workspace/ - the
docs/coverage/latest.json precedent. Carries the `workspace_live` marker,
deselected by the default addopts (`-m "not embeddings_real and not
workspace_live"`) so these never count as skipped. Run them with:

    uv run pytest -m workspace_live packages/queue/tests_queue/test_workspace_live.py

PR rows stay empty unless AGENTFLOW_SWEEP_PRS=1 (`gh pr list` per repo is
deliberately opt-in).
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from directive_queue_mcp import workspace as ws

_LIVE = Path(os.environ.get("AGENTFLOW_WORKSPACE", "C:/Github"))
_REPO_ROOT = Path(__file__).resolve().parents[3]

pytestmark = pytest.mark.workspace_live


@pytest.mark.timeout(900)
def test_repo_live_inventory_and_sweep_artifacts():
    """Excluded-shape inventory + existing-work sweep over the live workspace."""
    now = time.time()
    excluded = ws.excluded_inventory(_LIVE, now=now, dirty_budget_s=120.0)
    sweep = ws.workspace_sweep(
        _LIVE,
        prs=(lambda p: [line.strip() for line in subprocess.run(
            ["gh", "pr", "list", "--limit", "20",
             "--json", "number,title", "--template",
             "{{range .}}#{{.number}} {{.title}}{{println}}{{end}}"],
            capture_output=True, text=True, timeout=30, cwd=p).stdout.splitlines()
            if line.strip()])
        if os.environ.get("AGENTFLOW_SWEEP_PRS") else None)
    assert excluded and sweep, "live workspace produced no rows"

    out_dir = _REPO_ROOT / "docs" / "workspace"
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y-%m-%d", time.localtime(now))
    (out_dir / "excluded-dirs.md").write_text(
        f"# Excluded-shape inventory\n\nWorkspace children `discover_repos` "
        f"skips, {stamp}. Read-only report - reclaim goes through the janitor's "
        f"reapers only.\n\n{ws.render_excluded_inventory(excluded)}\n",
        encoding="utf-8")
    prs_note = ("Open PRs via gh pr list." if os.environ.get("AGENTFLOW_SWEEP_PRS")
                else "Open-PR probe off (AGENTFLOW_SWEEP_PRS unset).")
    (out_dir / "sweep.md").write_text(
        f"# Existing-work sweep\n\nPer-repo open work, {stamp}. {prs_note}\n\n"
        f"{ws.render_sweep(sweep)}\n",
        encoding="utf-8")


@pytest.mark.timeout(120)
def test_repo_live_enrollment_report_and_idempotency():
    """End-to-end enrollment pass: assess + plan for the freshly registered
    Svc_Monitor (artifacts propose via directive/PR), and the strict no-op on
    fully-enrolled Svc_Records_MCP."""
    dog = _LIVE / "Svc_Monitor"
    qb = _LIVE / "Svc_Records_MCP"
    plan = ws.enrollment_plan(dog, registered=True,
                              suite="uv run pytest -q")
    rerun = ws.enrollment_plan(dog, registered=True,
                               suite="uv run pytest -q")
    assert plan == rerun, "enrollment pass is not deterministic (no-op diff)"
    noop = ws.enrollment_plan(qb, registered=True)
    assert noop["enrolled"] and "verify_line" not in noop["proposed"], (
        "fully enrolled repo must produce a no-op plan")

    out_dir = _REPO_ROOT / "docs" / "workspace"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "enrollment-Svc_Monitor.json").write_text(
        json.dumps(plan, indent=1, default=str), encoding="utf-8")
    assert plan["assessment"]["verify_resolvable"]
