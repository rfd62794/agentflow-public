"""Running a directive's own check command and keeping the real output.

The command is never guessed. A guessed command that happens to pass is worse than
no command at all, because it manufactures evidence: the virtualenv failure of
2026-09-19 began with an agent deciding for itself how to run a repo's tests.

This module also parses the `<!-- outputs: ... -->` marker: the paths a directive
says it will create. dispatch passes them to preflight so a deliverable aimed at a
gitignored path fails before an agent spends a run discovering it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from devin_cli_mcp import config, launch

TAIL_CHARS = 2000
_MARKER = re.compile(r"<!--\s*check:\s*(.+?)\s*-->", re.DOTALL)
_OUTPUTS = re.compile(r"<!--\s*outputs?:\s*(.+?)\s*-->", re.DOTALL)


@dataclass(frozen=True)
class CheckResult:
    command: str
    exit_code: int
    output_tail: str
    timed_out: bool


def check_command(directive_text: str) -> str | None:
    match = _MARKER.search(directive_text)
    return match.group(1).strip() if match else None


def output_paths(directive_text: str) -> list[str]:
    """The paths a directive declares it will create (`<!-- outputs: a; b -->`)."""
    match = _OUTPUTS.search(directive_text)
    if not match:
        return []
    return [p.strip() for p in re.split(r"[;,]", match.group(1)) if p.strip()]


def run_check(command: str, worktree: Path) -> CheckResult:
    result = launch.run_shell(
        command, worktree, timeout=config.PREFLIGHT_TIMEOUT_SECONDS
    )
    return CheckResult(
        command=command,
        exit_code=result.exit_code,
        output_tail=result.stdout[-TAIL_CHARS:],
        timed_out=result.timed_out,
    )


def verify_directive(
    directive_path: Path | None, worktree: Path
) -> CheckResult | None:
    if directive_path is None:
        return None
    try:
        text = directive_path.read_text(encoding="utf-8")
    except OSError:
        return None
    command = check_command(text)
    if not command:
        return None
    return run_check(command, worktree)
