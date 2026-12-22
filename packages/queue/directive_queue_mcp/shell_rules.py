"""The last-position shell rules appended to every branch dispatch prompt.

Earlier prompt text half-permits the shapes that kill runs: PROBE_RULE points
at Get-Content/Get-ChildItem/Select-String and shows a bare Get-Process as the
Good example, and 2026-10-03 runs died on exactly those calls. One consolidated
block, appended after every other rule so recency overrides that advice. The
prompt is a single line (tests assert no "\\n"), so the "short lines" are
semicolon-separated clauses.
"""

SHELL_RULES = (
    "SHELL RULES (these override any earlier advice in this prompt): "
    "one simple command per tool call; "
    "no `;`, `&&`, `||` or `|` chains; "
    "no redirects (`>`, `>>`, `2>`, `2>$null`); "
    "never `cd <path> && ...` - the working directory is already the worktree; "
    "read, list and search files with the Read, Glob and Grep tools, never `ls`, "
    "`dir`, `Get-ChildItem`, `cat`, `Get-Content`, `Select-String`, `findstr` or "
    "`head`/`tail` pipes; "
    "no live process probing (no `Get-Process`, `tasklist`, `ps`, `kill`, pid checks); "
    "no `python -c` or other interpreter one-liners; "
    "a refused call ends the run, so when unsure use a built-in tool instead of a "
    "shell command; "
    "this block supersedes the Get-ChildItem/Get-Content/Select-String/Get-Process "
    "advice earlier in this prompt."
)


def shell_rules_block() -> str:
    """The prompt entry; a function so the caller has one seam."""
    return SHELL_RULES
