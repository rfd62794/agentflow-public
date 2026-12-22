"""The queue_snapshot specialist's command: count docs/directives/*.md by queue status.

Pure stdlib on purpose — the deterministic lane runs this file directly
(`uv run --no-project python ...`), outside the project environment, so nothing
here may import a workspace package. argv[1] is the repo root; cwd is the
default, which is what runner.run's cwd gives it (the directive worktree).
"""

from __future__ import annotations

import re
import sys
from datetime import date
from pathlib import Path

# Anchored so each marker only matches alone on its own line (optional
# surrounding whitespace) - identical anchoring to
# directive_queue_mcp.block_anchor.block_pattern, duplicated as a literal regex
# rather than imported: this module is pure stdlib by design (the deterministic
# lane runs it with `--no-project`, outside the project environment, so it may
# not import any workspace package - see the module docstring). Unanchored, a
# directive whose prose quotes the marker text (e.g. inside backticks) would
# make this start counting from that mention instead of the real block, and
# misreport - or fail to find - its Status.
_BLOCK = re.compile(r"^[ \t]*<!--\s*queue:start\s*-->[ \t\r]*$(.*?)^[ \t]*<!--\s*queue:end\s*-->[ \t\r]*$",
                    re.DOTALL | re.MULTILINE)
_STATUS = re.compile(r"^\|\s*Status\s*\|\s*(.*?)\s*\|", re.MULTILINE)


def counts(directives_dir: Path) -> dict[str, int]:
    """{status: n} over every directive that carries a queue block."""
    out: dict[str, int] = {}
    try:
        files = sorted(directives_dir.rglob("*.md"))
    except OSError:
        return out
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        block = _BLOCK.search(text)
        if not block:
            continue
        match = _STATUS.search(block.group(1))
        status = (match.group(1).strip() if match else "") or "?"
        out[status] = out.get(status, 0) + 1
    return out


def main() -> int:
    root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path.cwd()
    found = counts(root / "docs" / "directives")
    if not found:
        print("queue snapshot: no directives found")
        return 0
    print(f"queue snapshot {date.today().isoformat()}: {sum(found.values())} directives")
    for status in sorted(found):
        print(f"  {status}: {found[status]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
