"""Secret-pattern warning count for the trajectory harvester (silver spec §3.9,
rollout D0); D1 does the actual redaction. Split out of trajectory_records.py
under the 600-line architecture ratchet - trajectory_records re-exports
_secret_hits, so callers keep reaching it there.
"""

from __future__ import annotations


def _iter_strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _iter_strings(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _iter_strings(v)


def _secret_hits(record) -> int:
    """Count - never strip - credential-shaped lines, each line once.

    Only directive_lint's credential shape counts: silver._SECRET_RE also
    matches ordinary prose ("token", "KEY="), and counting it on top would
    inflate the warning with every line that merely talks about secrets."""
    # Import order matters: directive_lint_checks can only initialize through
    # directive_lint's own tail import (it imports Finding/check back).
    from agentflow_loop import directive_lint                 # noqa: F401
    from agentflow_loop import directive_lint_checks
    return sum(1 for s in _iter_strings(record) for line in s.splitlines()
               if directive_lint_checks._is_credential_shaped(line))
