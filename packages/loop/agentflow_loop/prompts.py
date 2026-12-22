"""The loop's prompts as catalog PromptSpec files (agentflow_loop/prompt_defs/*.md).

docs/directives/Agent_Types_Unify_Directive.md: the prompts that matter were inline Python
strings - not reusable, not overridable, not in `agentflow capabilities`. Each now lives in
one markdown file with PromptSpec frontmatter; the module constants that used to hold the text
read it from here, so every caller and every `.format(...)` is unchanged.

`text(name)` is the body under the frontmatter, byte for byte, minus the one newline that ends
the file.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

DIR = Path(__file__).resolve().parent / "prompt_defs"


@lru_cache(maxsize=None)
def text(name: str) -> str:
    raw = (DIR / f"{name}.md").read_text(encoding="utf-8")
    if not raw.startswith("---\n"):
        raise ValueError(f"{name}.md: no '---' frontmatter")
    end = raw.find("\n---\n", 4)
    if end < 0:
        raise ValueError(f"{name}.md: frontmatter is not closed")
    body = raw[end + len("\n---\n"):]
    return body[:-1] if body.endswith("\n") else body
