"""Deterministic merge of one directive file whose two sides both changed.

The reconcile step (docs/superpowers/specs/2026-10-04-main-reconcile.md §3)
hits an add/add conflict when the same directive exists on two remotes with a
differing body and diverged queue blocks - exactly the case
`store._resolve_queue_conflicts` refuses, because it only resolves when
everything outside the block is identical. This module is the pure half of
the rule that resolves it: C's body wins outright, and the queue block merges
as the union of both status logs with the table fields taken from whichever
side logged last ("newest write wins, nothing is dropped" - the same rule the
existing resolver applies, extended to a body that diverged).

Strings in, string-or-None out - no file, git, or environment access. None
always means "abort the merge and report", never a guess.
"""

from __future__ import annotations

import dataclasses

from directive_queue_mcp import queue_block as qb


def merge_directive(c_text: str, other_text: str) -> str | None:
    """Merge two versions of one directive file; None when the rule can't decide.

    `c_text` is the canonical side: its body (everything outside the
    <!-- queue:start -->...<!-- queue:end --> block) is kept byte-for-byte and
    its table fields win ties. `other_text` contributes status-log lines and,
    when its last log line sorts later than C's, the table fields.

    Line endings follow C: both inputs are normalised to \\n first, and when C
    used CRLF the result is translated back so the merged file keeps the
    checkout's convention.
    """
    c_crlf = "\r\n" in c_text
    c_norm = c_text.replace("\r\n", "\n")
    o_norm = other_text.replace("\r\n", "\n")

    c_state = qb.parse(c_norm)
    o_state = qb.parse(o_norm)
    if c_state is None or o_state is None:
        return None

    # The union is sorted so the result is deterministic regardless of each
    # side's append order, and deduplicated by full line: a transition both
    # sides recorded lands once, a line only one side has is always kept.
    merged_log = tuple(sorted(set(c_state.log) | set(o_state.log)))
    other_is_later = bool(o_state.log) and (
        not c_state.log or o_state.log[-1] > c_state.log[-1]
    )
    winner = o_state if other_is_later else c_state
    merged = dataclasses.replace(winner, log=merged_log)

    try:
        # splice rewrites only the marked block of c_norm, so the body stays
        # byte-identical to C's whatever other_text's prose says.
        resolved = qb.splice(c_norm, merged)
    except qb.TransitionError:
        return None

    # Never drop a line: the rendered block must carry the whole union. A
    # corrupt span that produced something else aborts to a human rather than
    # committing a merge that silently lost a transition.
    check = qb.parse(resolved)
    if check is None or set(check.log) != set(merged_log):
        return None

    return resolved.replace("\n", "\r\n") if c_crlf else resolved
