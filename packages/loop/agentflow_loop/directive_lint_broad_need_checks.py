"""`sandbox-need-too-broad`: run `sandbox.validate` over the declared needs.

`sandbox.validate` is the last word on whether a `## Sandbox needs` entry is
grantable - `Exec(uv run python)` collapsing to `python -c` access,
`Exec(uv run agentflow)` opening the never-grantable merge family. Until now
nothing ran it over the directive's own entries before dispatch: the lint
only preflighted missing grants (`sandbox-needs-preflight`), so a too-broad
entry surfaced at approve/dispatch time, after approval (2026-10-11 death
class 2). This check asks the same question in EVERY lint mode - the
declaration is wrong at authoring time whoever the assignee is - one error
per refused rule, line pointing at the `## Sandbox needs` heading. No
refusal rule is reimplemented here: a form `validate` does not flag is out
of scope.

Its own module for the size ratchet; registered from
directive_lint_sandbox_checks._register_preflight_checks (function-level
import) so directive_lint.py stays untouched and the edge stays acyclic.
"""

from __future__ import annotations

from pathlib import Path

from agentflow_loop.directive_lint import Finding, LintContext, check
from agentflow_loop.directive_lint_sandbox_checks import _needs_heading_line


@check
def sandbox_need_too_broad(text: str, path: Path, ctx: LintContext) -> list[Finding]:
    """One error per `## Sandbox needs` rule `sandbox.validate` refuses.

    The whole evaluation is guarded so a validate() bug degrades to one
    warning, never a lint failure - the same degrade shape
    `sandbox_needs_preflight` uses."""
    try:
        from directive_queue_mcp import sandbox
        reasons = sandbox.validate(sandbox.parse_needs(text).rules)
    except Exception as exc:                                        # noqa: BLE001
        return [Finding(path, None, "sandbox-need-too-broad",
                        f"sandbox-need-too-broad: could not evaluate: {exc}",
                        "warning")]
    line = _needs_heading_line(text)
    return [Finding(path, line, "sandbox-need-too-broad",
                    f"sandbox-need-too-broad: {reason}")
            for reason in reasons]
