"""Everything that must be true before a run is launched.

A dispatch that fails here starts nothing at all. The alternative — discovering a
broken config, an unrunnable test command, or a deliverable path that .gitignore
swallows mid-flight — is what left the queue claiming In progress with no agent
behind it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from devin_cli_mcp import config, launch


@dataclass
class Report:
    ok: bool = True
    failures: list[str] = field(default_factory=list)

    def fail(self, reason: str) -> None:
        self.ok = False
        self.failures.append(reason)


def _doctor_ok() -> tuple[bool, str]:
    if not Path(config.DEVIN_CLI_PATH).exists():
        return False, f"devin CLI not found at {config.DEVIN_CLI_PATH}"
    result = launch.run_blocking(
        [str(config.DEVIN_CLI_PATH), "doctor"], Path.cwd(), timeout=60
    )
    if result.timed_out:
        return False, "devin doctor timed out"
    if result.exit_code != 0:
        return False, f"devin doctor failed: {result.stdout.strip()[:200]}"
    return True, ""


def _is_ignored(worktree: Path, output: str) -> bool:
    """True if git check-ignore matches the path. Absolute paths are made relative."""
    path = Path(output)
    if path.is_absolute():
        try:
            path = path.relative_to(worktree)
        except ValueError:
            pass
    result = launch.run_blocking(
        ["git", "check-ignore", str(path)], worktree, timeout=60
    )
    return result.exit_code == 0


def check(
    worktree: Path,
    check_command: str | None,
    output_paths: list[str] | None = None,
) -> Report:
    report = Report()

    if not worktree.exists():
        report.fail(f"worktree {worktree} does not exist")
        return report

    ok, why = _doctor_ok()
    if not ok:
        report.fail(f"devin doctor: {why}")

    status = launch.run_blocking(["git", "status", "--porcelain"], worktree, timeout=60)
    if status.exit_code != 0:
        report.fail(f"git status failed in {worktree}")
    elif status.stdout.strip():
        report.fail(f"worktree has uncommitted changes: {status.stdout.strip()[:200]}")

    for output in output_paths or []:
        if _is_ignored(worktree, output):
            report.fail(
                f"output path {output} is ignored by .gitignore; "
                "work written there could never be committed"
            )

    if check_command:
        result = launch.run_shell(
            check_command, worktree, timeout=config.PREFLIGHT_TIMEOUT_SECONDS
        )
        if result.timed_out:
            report.fail(f"check command timed out: {check_command}")
        elif result.exit_code != 0:
            report.fail(
                f"check command failed before launch ({result.exit_code}): {check_command}"
            )

    return report
