"""The shell contract, as an always-on Devin rule rather than prompt prose.

Devin reads .windsurf/rules/*.md as always-on context. Three headless runs died
on 2026-09-19 because the same contract, stated in the prompt, was not followed:
a heredoc commit, a `cat … && find … | head` chain, and a `for p in …` loop.
"""

from __future__ import annotations

from pathlib import Path

RULES_FILENAME = "devin-harness.md"

RULES_TEXT = """\
# Headless run contract

This session was started by the directive queue with no human at the keyboard. A
refused command ends the run silently, so these are hard rules, not preferences.

- Run shell commands **one at a time**. No `&&` or `;` chains, no `$(...)`, no
  heredocs, no `cat` of a file into a command.
- Commit with a plain single-line message: `git commit -m "one line"`.
- Do not start servers, daemons, watchers, or interactive smoke tests. Verify with
  the test suite.
- Use the `python` already on PATH. Do not probe for other interpreters and do not
  run shell loops looking for one. If that interpreter is wrong for the task, stop
  and report Blocked saying so.
- Never merge, rebase onto, or push to the default branch.
- If a command is refused, stop and call `set_directive_status` with
  `status='Blocked'` and the refused command in `note`.
"""


def write_rules(worktree: Path) -> Path:
    """Write the harness rule into a worktree, leaving any repo-owned rule alone."""
    target = worktree / ".windsurf" / "rules" / RULES_FILENAME
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(RULES_TEXT, encoding="utf-8")
    return target
