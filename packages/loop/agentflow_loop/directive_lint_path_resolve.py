"""Resolve shorthand path citations for the dispatch-path-missing lint rule.

Pure helpers, no I/O: the rule fetches the tracked-file list at the base tip
and hands it here.
"""

from __future__ import annotations

from collections.abc import Sequence

# A cited path on a line containing one of these phrases is being talked about
# *because* it is absent (a docs-freshness directive quoting deleted paths, or a
# report file the run itself will create). The rule downgrades such a citation
# from an error to a `dispatch-path-unverified` warning. Deliberately a plain
# case-insensitive substring list - no NLP; a false downgrade costs a warning,
# a false error refuses a valid approve().
CITED_AS_ABSENT_PHRASES: tuple[str, ...] = (
    "deleted", "does not exist", "not found", "missing",
    "will create", "creates", "produces", "output",
)


def cited_as_absent(line: str) -> bool:
    """True when the line carries an explicit 'this path is absent/new' phrase."""
    low = line.lower()
    return any(p in low for p in CITED_AS_ABSENT_PHRASES)


def resolve_cited_path(cited: str, tracked: Sequence[str]) -> str | None:
    """The tracked path a citation names: exact match first, else the single
    tracked path ending in ``"/" + cited``. None for zero or several matches."""
    if cited in tracked:
        return cited
    suffix = "/" + cited
    hits = [t for t in tracked if t.endswith(suffix)]
    return hits[0] if len(hits) == 1 else None
