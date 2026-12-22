"""The `## Completion criteria` section — which criteria a directive declares and
the pytest node ids each one pins.

Same discipline as subtasks.py/sandbox.py: pure text in, structured data out, no
I/O. The review gate (agentflow_loop.precheck) collects the `<!-- test: <id> -->`
tags so `pytest --collect-only` can prove each named test exists; the directive
linter reads the item list to nudge authors toward tagging (the
Review_Gate_Scope_Criteria directive, determinism note ranked proposal #4).

Lives beside queue_block.py rather than inside it: queue_block.py sits at the
600-line architecture ratchet (docs/architecture/violations-baseline.txt) — the
same reason block_anchor.py is its own module.
"""

from __future__ import annotations

import re

# Loose heading match on purpose: the convention numbers its sections
# ("## 7. Completion criteria") and directive_lint's _REQUIRED_SECTIONS matches
# the heading text by substring the same way.
_HEADING_RE = re.compile(r"^#{1,6}\s+.*?completion criteria", re.IGNORECASE)
# The section ends at the next h1/h2 heading; ### subsections stay inside it —
# the subtasks/sandbox convention.
_SECTION_END_RE = re.compile(r"^#{1,2}(?:\s|$)")
_FENCE_RE = re.compile(r"^\s*```")
# A criterion line: a bullet (`-`, `- [ ]`) or a numbered item (`1.`, `2)`).
_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+\S")
_TEST_RE = re.compile(r"<!--\s*test:\s*(.+?)\s*-->")


def criteria_section(text: str) -> list[str]:
    """The `## Completion criteria` section's body lines, ending at the next
    h1/h2. Fenced blocks inside it are example text, never parsed — the same
    fence-blindness rule precheck's markers follow."""
    lines: list[str] = []
    in_section = in_fence = False
    for line in (text or "").splitlines():
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if not in_section:
            if _HEADING_RE.match(line):
                in_section = True
            continue
        if _SECTION_END_RE.match(line):
            break
        lines.append(line)
    return lines


def criteria_items(text: str) -> list[str]:
    """The criterion lines themselves — the section's bullet/numbered items."""
    return [line for line in criteria_section(text) if _ITEM_RE.match(line)]


def criteria_tests(text: str) -> list[str]:
    """Every `<!-- test: <node id> -->` tag in the criteria section, in order."""
    return [match.group(1).strip()
            for line in criteria_section(text)
            for match in _TEST_RE.finditer(line)]
