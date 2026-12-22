"""Reading a directive's Status row without importing the queue.

The harness must not depend on DirectiveQueueMCP — the dependency runs the other
way — so it reads the one field it needs out of the queue block, and treats an
unreadable or absent block as "unknown" rather than guessing.
"""

from __future__ import annotations

import re
from pathlib import Path

_STATUS = re.compile(r"^\|\s*Status\s*\|\s*(?P<status>[^|]+?)\s*\|", re.MULTILINE)


def read(directive_path: Path) -> str:
    try:
        text = directive_path.read_text(encoding="utf-8")
    except OSError:
        return "unknown"
    match = _STATUS.search(text)
    return match.group("status").strip() if match else "unknown"
