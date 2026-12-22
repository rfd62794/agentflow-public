"""One real tick, end to end, against fake `claude` and `devin` executables.

Real config file, real queue scanner, real git repo, real trigger files, real subprocess
launch of the agent CLI - only the two agent CLIs are fakes, so nothing is spent.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from agentflow_loop import config, tick
from tests_loop.conftest import afshim_exe

REVIEW = {"summary": "looks fine", "verdict": "approve", "details_md": "No findings."}


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@e", *args],
                          check=True, capture_output=True, text=True).stdout


def shim(folder: Path, name: str, body: str) -> Path:
    """A fake agent CLI: an executable sh script elsewhere; on Windows a compiled
    afshim launcher (<name>.exe -> fake_<name>.py beside it). A .cmd wrapper cannot
    carry the headless run's args: cmd.exe re-parses the command line and mangles
    every quote in the review prompt, so the fake never ran (main-red 2026-11-29)."""
    script = folder / f"fake_{name}.py"
    script.write_text(body, encoding="utf-8")
    if os.name == "nt":
        exe = folder / f"{name}.exe"
        if not exe.exists() or exe.stat().st_mtime < script.stat().st_mtime:
            shutil.copy2(afshim_exe(folder), exe)
        return exe
    cmd = folder / name
    cmd.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
    cmd.chmod(0o755)
    return cmd


FAKE_CLAUDE = f"""
import json, sys
if sys.argv[1:3] == ["auth", "status"]:
    print(json.dumps({{"loggedIn": True, "authMethod": "claude.ai", "orgId": "org-1"}}))
else:
    contract = "```json\\n" + json.dumps({json.dumps(REVIEW)}) + "\\n```"
    print(json.dumps({{"session_id": "s1", "result": contract, "total_cost_usd": 0.01,
                      "usage": {{"input_tokens": 3, "output_tokens": 2}},
                      "modelUsage": {{"claude-sonnet-5": {{}}}}}}))
"""

FAKE_DEVIN = """
import sys
if sys.argv[1:3] == ["auth", "status"]:
    print("Account:\\n  Tier:              Devin Pro\\n  Team ID:           team-1")
"""

DIRECTIVE = """# Demo directive

Do a thing.

<!-- queue:start -->
## Queue

| Field | Value |
|---|---|
| Status | Review |
| Assigned to | devin |
| Branch | feature/demo |
| Base branch | - |

**Status log**
- 2026-09-21 10:00 · devin · In progress → Review — done
<!-- queue:end -->
"""


@pytest.fixture
def install(tmp_path):
    ws = tmp_path / "ws"
    repo = ws / "DemoRepo"
    (repo / "docs" / "directives").mkdir(parents=True)
    git(tmp_path, "init", "-q", "-b", "main", str(repo))
    (repo / "README.md").write_text("demo\n", encoding="utf-8")
    (repo / "docs" / "directives" / "Demo_Directive.md").write_text(DIRECTIVE, encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "init")
    git(repo, "branch", "feature/demo")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    claude = shim(bin_dir, "claude", FAKE_CLAUDE)
    devin = shim(bin_dir, "devin", FAKE_DEVIN)
    state = tmp_path / "state"
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f"""
[install]
name = "e2e"
workspace = "{ws.as_posix()}"
state_dir = "{state.as_posix()}"
[approvers]
humans = ["robert"]
[accounts.claude]
auth_method = "claude.ai"
org_id = "org-1"
[accounts.devin]
team_id = "team-1"
[limits]
min_free_ram_gb = 0
[cli]
claude = "{claude.as_posix()}"
devin = "{devin.as_posix()}"
""", encoding="utf-8")
    return config.load(cfg), repo


def test_a_branch_in_review_gets_a_headless_review(install):
    settings, repo = install
    before = git(repo, "status", "--porcelain")

    out = tick.run(settings)

    assert out.get("headless") == 1, out
    notes = list(settings.reviews.glob("DemoRepo--*.md"))
    assert len(notes) == 1 and "approve" in notes[0].read_text(encoding="utf-8")
    rows = [json.loads(l) for l in settings.ledger_file.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1 and rows[0]["task"] == "review:DemoRepo/Demo_Directive.md"
    assert "looks fine" in settings.digest.read_text(encoding="utf-8")
    assert git(repo, "status", "--porcelain") == before     # nothing written into the workspace


def test_a_second_tick_does_not_review_the_same_commit_again(install):
    settings, _ = install
    tick.run(settings)
    assert tick.run(settings).get("headless") == 0


def test_wrong_devin_team_stops_the_tick(install, tmp_path):
    settings, _ = install
    text = settings.source.read_text(encoding="utf-8").replace('team_id = "team-1"', 'team_id = "team-2"')
    settings.source.write_text(text, encoding="utf-8")
    settings = config.load(settings.source)
    out = tick.run(settings)
    assert "account check failed" in out["skipped"] and "team-2" in out["skipped"]
    assert not settings.reviews.exists()
