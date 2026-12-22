"""`grant-gap` warnings for commands a directive names but never grants.

One of the 2026-10-11 run-death classes was a grant/command drift knowable
from the directive's own text: `Exec(uv run --no-sync agentflow lint)`
declared while the steps ran `uv run agentflow lint` - grants match by token
PREFIX, so the `--no-sync` form never covered it - and `agentflow <sub>
--help` probes named in prose with no grant at all. Dispatch already errors
on the commands it can prove the run will type (`dispatch-command-refused`:
tagged shell fences, run-led spans, Verification-fence lines); this check
warns - never errors - about the rest, the commands a run may merely TRY:
every inline code span and every fenced `uv`/`agentflow`/`pytest`/`npx` line
outside `## Sandbox needs` and the first Verification fence region. Its own
module for the size ratchet; registered from
directive_lint_sandbox_checks._register_preflight_checks (function-level
import) so directive_lint.py stays untouched and the edge stays acyclic.
"""

from __future__ import annotations

import re
from pathlib import Path

from agentflow_loop.directive_lint import Finding, LintContext, check
from agentflow_loop.directive_lint_checks import (
    _SECTION_END_RE,
    _SECTION_HEAD_RE,
    _VERIF_WORDS,
    _content_lines,
)
from agentflow_loop.directive_lint_dispatch_checks import (
    _HEADING_MARK_RE,
    _NEEDS_END_RE,
    _NEEDS_HEADING_RE,
)
from agentflow_loop.directive_lint_verification_checks import _LEAD_WORD_RE

_FENCE_LEADS = frozenset({"uv", "agentflow", "pytest", "npx"})
_CODE_SPAN_RE = re.compile(r"`([^`\n]+)`")
_AGENTFLOW_SUB_RE = re.compile(r"agentflow\s+([a-z][a-z-]+)")


def _verification_fence_lines(lines) -> set[int]:
    """Fenced line numbers inside the first `## Verification`/`## Tests`
    section - `_dispatch_command_refused` already errors there, so the sweep
    skips the region outright rather than deduping against it."""
    head = next((i for i, (_n, line, f) in enumerate(lines)
                 if not f and (m := _SECTION_HEAD_RE.match(line))
                 and any(w in m.group(1).lower() for w in _VERIF_WORDS)), None)
    if head is None:
        return set()
    out: set[int] = set()
    for n, line, in_fence in lines[head + 1:]:
        if not in_fence and _SECTION_END_RE.match(line):
            break
        if in_fence:
            out.add(n)
    return out


def _candidates(lines, verif_fences: set[int], sandbox) -> list[tuple[int, str]]:
    """(line, command) pairs: inline code spans anywhere, plus fenced lines
    led by a runner word - outside `## Sandbox needs`, outside the first
    Verification fence region, and never on a prohibition line ("do not",
    "never", "NOT" name what the run must NOT type)."""
    out: list[tuple[int, str]] = []
    in_needs = False
    for n, line, in_fence in lines:
        if not in_fence and _HEADING_MARK_RE.match(line):
            if _NEEDS_HEADING_RE.match(line.strip()):
                in_needs = True
            elif _NEEDS_END_RE.match(line):
                in_needs = False
        if in_needs or n in verif_fences:
            continue
        low = line.lower()
        if "do not" in low or "never" in low or "NOT" in line:
            continue
        if in_fence:
            lead = _LEAD_WORD_RE.match(line)
            if lead and lead.group(1).lower() in _FENCE_LEADS:
                out += [(n, cmd) for cmd in sandbox._command_lines(line)]
            continue
        for m in _CODE_SPAN_RE.finditer(line):
            out += [(n, cmd) for cmd in sandbox._command_lines(m.group(1))]
    return out


@check
def grant_gap(text: str, path: Path, ctx: LintContext) -> list[Finding]:
    """One warning per command a run may try that no allow rule or declared
    `Exec(...)` need covers (deduped against `dispatch-command-refused`'s
    reasons), plus one per `agentflow <sub>` whose `<sub> --help` exploration
    form is uncovered. Dispatch mode only, Devin/free assignees only - the
    same gate `_dispatch_command_refused` applies."""
    if not ctx.dispatch:
        return []
    if ctx.state is None or ctx.state.assigned_to is None:
        return []
    from directive_queue_mcp import config as qconfig, runner, sandbox

    if ctx.state.assigned_to not in runner.DEVIN_AGENTS + runner.FREE_AGENTS:
        return []
    allow, deny = qconfig.load_devin_rules()
    lines = _content_lines(text)
    verif_fences = _verification_fence_lines(lines)
    findings: list[Finding] = []
    seen = set(sandbox.refused_commands(text, allow=allow, deny=deny))
    warned_subs: set[str] = set()
    for n, cmd in _candidates(lines, verif_fences, sandbox):
        reasons = sandbox._refused_reasons([cmd], allow, deny, text)
        if reasons:
            sub = _AGENTFLOW_SUB_RE.search(cmd)
            if sub:
                warned_subs.add(sub.group(1))
        for reason in reasons:
            if reason in seen:
                continue
            seen.add(reason)
            findings.append(Finding(
                path, n, "grant-gap",
                f"grant-gap: {reason}; declare an Exec grant whose tokens are "
                'a PREFIX of this exact form (a grant for "uv run --no-sync '
                'agentflow lint" does NOT cover "uv run agentflow lint")',
                "warning"))
    granted = list(allow) + sandbox.parse_needs(text).rules
    for n, line, _f in lines:
        for m in _AGENTFLOW_SUB_RE.finditer(line):
            sub = m.group(1)
            if sub in warned_subs:
                continue
            if sandbox._prefix_hit(f"agentflow {sub} --help".split(), granted) \
                    or sandbox._prefix_hit(
                            f"uv run agentflow {sub} --help".split(), granted):
                continue
            warned_subs.add(sub)
            findings.append(Finding(
                path, n, "grant-gap",
                f"exploration form agentflow {sub} --help is not covered",
                "warning"))
    return findings
