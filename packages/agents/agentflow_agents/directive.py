"""The `## Specialist` section a tobor directive carries.

`assigned_to: tobor` alone means the legacy `openclaw agent` dispatch. Adding a
`## Specialist` section names a roster entry instead:

    ## Specialist: summarizer

    <task text handed to the specialist>

or, equivalently, the name on the section body's first line:

    ## Specialist

    summarizer
    <task text>

specialist_request() returns (name, task_text) or None — None means the
directive asked for plain tobor and the queue takes the OpenClaw path.
"""

from __future__ import annotations

import re

_HEADING_RE = re.compile(r"^##\s+Specialist\b\s*:?[ \t]*([A-Za-z0-9_-]+)?[ \t]*$", re.MULTILINE)
_NEXT_HEADING_RE = re.compile(r"^##\s", re.MULTILINE)
_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def specialist_request(text: str) -> tuple[str, str] | None:
    """(name, task_text) from a directive's `## Specialist` section, or None."""
    match = _HEADING_RE.search(text or "")
    if match is None:
        return None
    rest = text[match.end():]
    following = _NEXT_HEADING_RE.search(rest)
    body = rest[:following.start()] if following else rest
    lines = [line for line in body.splitlines()]
    name = match.group(1)
    if not name:
        # A bare heading names the specialist on the body's first non-empty line.
        for i, line in enumerate(lines):
            stripped = line.strip()
            if stripped:
                name = stripped.split()[0].rstrip(":")
                lines = lines[i + 1:]
                break
    if not name or not _NAME_RE.match(name):
        return None
    return name, "\n".join(lines).strip()
