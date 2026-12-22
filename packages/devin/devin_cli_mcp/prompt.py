"""The task prompt. The shell contract lives in rules.py, not here — stating it
twice is how it drifts."""

from __future__ import annotations

from pathlib import Path

from devin_cli_mcp import config, session_title


def build(
    directive_path: Path,
    repo: str,
    filename: str,
    branch: str | None,
    workdir: Path,
) -> str:
    parts = [
        f"You are working on the directive at {directive_path} (repo {repo}).",
        "Read it in full and follow it exactly; its scope, rules and completion "
        "criteria are not suggestions.",
    ]
    if branch:
        parts += [
            f"Work only in {workdir}, which is a git worktree on branch {branch}.",
            f"Commit your work to {branch} with clear messages.",
        ]
    parts += [
        f"When finished, call the directive-queue tool set_directive_status("
        f"repo={repo!r}, filename={filename!r}, status='Review', "
        f"expected_status='In progress'"
        + (f", branch={branch!r}" if branch else "")
        + ").",
        "If you cannot finish, call set_directive_status with status='Blocked', "
        "expected_status='In progress', and a one-line reason in note.",
        "Only Robert marks work Done.",
    ]
    title = session_title.format_title(repo, directive_path.stem)
    return f"{title}\n{' '.join(parts)}"


def write(text: str, session_slug: str) -> Path:
    config.PROMPTS_DIR.mkdir(parents=True, exist_ok=True)
    path = config.PROMPTS_DIR / f"{session_slug}.prompt.txt"
    path.write_text(text, encoding="utf-8")
    return path
