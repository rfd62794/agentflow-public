"""Scope-entry matching for already_on_main: glob matcher, presence test, and
the per-branch classification (exact / shorthand / ambiguous / none)."""

from __future__ import annotations

import re
from dataclasses import dataclass


def _scope_hit(path: str, scope: list[str]) -> bool:
    """True when the changed path lands inside the declared scope."""
    return any(_present(entry, [path]) for entry in scope)


@dataclass(frozen=True)
class ScopeMatch:
    """How one scope entry lands on the files a branch touched: `exact` (a
    touched file equals the literal or sits under it - or a glob matched;
    the rule _present already measures), `shorthand` (a literal that exactly
    one touched file carries as a `/<entry>` path-component tail -
    `viewer/health.py` meets `src/pokeagent/viewer/health.py`), `ambiguous`
    (two or more touched files share the tail - it points at nothing), or
    `none`. `files` are the touched files behind the verdict - the tied
    files an `ambiguous` report names."""
    kind: str
    files: tuple = ()


def classify_scope(scope: list[str], touched: set[str]) -> dict[str, ScopeMatch]:
    """Classify each scope entry against `touched` -> {entry: ScopeMatch}.

    A literal is `exact` under today's rule (equal or directory prefix);
    otherwise `shorthand` when exactly one touched file carries it as a
    `/<entry>` tail, `ambiguous` when two or more do, `none` when none do.
    The boundary is a path component, so `health.py` never reaches
    `src/x_health.py`. A glob classifies `exact` when it matches a touched
    file and `none` when it does not - glob matching itself is unchanged.
    """
    out: dict[str, ScopeMatch] = {}
    for entry in scope:
        if any(c in entry for c in "*?["):
            matcher = _scope_matcher(entry)
            hits = tuple(sorted(p for p in touched if matcher.match(p)))
            out[entry] = ScopeMatch("exact" if hits else "none", hits)
            continue
        exact = tuple(sorted(p for p in touched
                             if p == entry or p.startswith(entry + "/")))
        if exact:
            out[entry] = ScopeMatch("exact", exact)
            continue
        tail = tuple(sorted(p for p in touched if p.endswith("/" + entry)))
        if len(tail) > 1:
            out[entry] = ScopeMatch("ambiguous", tail)
        elif tail:
            out[entry] = ScopeMatch("shorthand", tail)
        else:
            out[entry] = ScopeMatch("none")
    return out


def _classified_hit(path: str, classified: dict[str, ScopeMatch]) -> bool:
    """_scope_hit under the branch-wide classification: an `exact` entry
    matches by its own rule, a `shorthand` matches only the one touched file
    carrying the tail, and `ambiguous`/`none` never match."""
    for entry, match in classified.items():
        if match.kind == "exact" and _scope_hit(path, [entry]):
            return True
        if match.kind == "shorthand" and path.endswith("/" + entry):
            return True
    return False


def _scope_matcher(glob: str) -> re.Pattern:
    """One scope glob -> a regex over repo-relative paths: `*` and `?` never
    cross `/`, `**` crosses directories (`a/**` is everything under a/, and
    `a/**/b` matches a/b as well as a/x/b). Copied verbatim from
    agentflow_loop.precheck._scope_matcher - the marker means the same set of
    files here as it does there."""
    segs = [s for s in glob.split("/") if s != ""]
    parts: list[str] = []
    for i, seg in enumerate(segs):
        if seg == "**":
            parts.append(r"(?:[^/]+/)*" if i < len(segs) - 1 else r".*")
            continue
        parts.append(
            "".join(r"[^/]*" if c == "*" else r"[^/]" if c == "?" else re.escape(c)
                    for c in seg)
            + ("/" if i < len(segs) - 1 else ""))
    return re.compile("^" + "".join(parts) + "$")


def _present(path: str, tree: list[str]) -> bool:
    """True when the target's file list carries `path`. `git ls-tree`'s
    pathspec takes a literal path or directory prefix, not the scope marker's
    glob syntax, so the presence check matches the listed paths itself - the
    scope glob semantics for a pattern, git's own prefix rule for a literal
    (`src` covers `src/app.py`, matching what `git log -- src` measures)."""
    if any(c in path for c in "*?["):
        matcher = _scope_matcher(path)
        return any(matcher.match(entry) for entry in tree)
    return any(entry == path or entry.startswith(path + "/") for entry in tree)
