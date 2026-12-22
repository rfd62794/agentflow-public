"""The dispatched session's title: ``<repo> · <Directive>``.

Devin derives the session name shown in the Agentic Management View from the
first line of the prompt, so this is the one lever we have. Pure formatter —
no I/O.
"""

from __future__ import annotations

MAX_LEN = 80
_SEP = " · "
_ELLIPSIS = "…"
_SUFFIX = " Directive"


def format_title(repo: str, directive_stem: str) -> str:
    """Return ``<repo> · <Directive>`` capped at MAX_LEN characters.

    ``<Directive>`` is the stem with underscores turned to spaces and a
    trailing `` Directive`` removed; it is the part truncated when the
    whole title would exceed the cap.
    """
    name = directive_stem.replace("_", " ")
    if name.endswith(_SUFFIX):
        name = name[: -len(_SUFFIX)]
    budget = MAX_LEN - len(repo) - len(_SEP)
    if len(name) > budget:
        name = name[: max(budget - len(_ELLIPSIS), 0)].rstrip() + _ELLIPSIS
    return f"{repo}{_SEP}{name}"
