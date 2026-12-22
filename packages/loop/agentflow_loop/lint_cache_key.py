"""lint_cache_key — the rules-version half of the lint result cache key.

The cache key is path + mtime + branch head sha + a rules version. The
version used to be a hand-bumped constant in directive_lint_rules — a
convention that has now failed twice (the 2026-10-04 stale-cache surprise
during the #1609 verification, and PR #680 on 2026-10-10 changing a rule
without bumping it). Hashing the directive_lint*.py sources makes the
version track the code by itself: a rule edit is a new key, so a stale
lint_cache.json misses instead of replaying yesterday's findings.

Imports nothing from the lint modules — the one-way import edge in
directive_lint_rules' module docstring still holds.
"""

from __future__ import annotations

import functools
import hashlib
from pathlib import Path

# The directory the glob runs against — a module attribute so a test can
# point the hash at a temp dir with monkeypatch.
RULES_DIR = Path(__file__).parent


@functools.lru_cache(maxsize=None)
def rules_version() -> str:
    """The first 12 hex chars of a sha256 over the sorted (file name, bytes)
    pairs of every directive_lint*.py in the package dir — directive_lint.py
    itself plus every directive_lint_* check module (lint_cache_key.py is
    deliberately not matched). Computed once per process. `unversioned` when
    a file cannot be read: a cache miss every run is the safe failure, never
    a crash."""
    try:
        h = hashlib.sha256()
        for p in sorted(RULES_DIR.glob("directive_lint*.py")):
            h.update(p.name.encode("utf-8"))
            h.update(p.read_bytes())
        return h.hexdigest()[:12]
    except OSError:
        return "unversioned"
