"""Human-only directives: question sheets Robert answers by hand.

Nothing ever dispatches them, so rules that ask a directive to "name the command
that proves the work" (verification-missing) do not apply. Kept in its own module
because directive_lint_checks.py is at the 600-line ratchet.
"""

from __future__ import annotations

from pathlib import Path

AUTO_QUESTION_SHEET_PREFIX = "Auto_missing-direction"


def is_human_only(path: Path, assigned_to: str | None) -> bool:
    """True when the directive is assigned to robert (any case) or is an
    auto-generated `Auto_missing-direction*` question sheet."""
    if path.name.startswith(AUTO_QUESTION_SHEET_PREFIX):
        return True
    return (assigned_to or "").strip().lower() == "robert"
