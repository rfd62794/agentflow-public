"""The deterministic core's reserved queue actor (Core_Merge_Closes_Row WP1).

`agentflow-core` is the name `agentflow_loop.core_close.close` passes when the
merge gate has just proved a merge and the row still says Review. It is an
internal call argument, never an identity: queue-side `cli_actor` / `_scoped_actor`
turn the name into "unknown" when a session presents it, and `entity_tokens`
refuses to enroll a token under it. It sits in none of HUMAN_ACTORS,
DELEGATE_ACTORS, DISPATCH_ACTORS (queue_block pins that with a module-level
assert) and is not the policy actor.

Lives beside queue_block, which re-exports both names, because queue_block
sits one line under the architecture ratchet's 600-line ceiling.
Pure text in, bool out - no file or git I/O.
"""

from __future__ import annotations

import re

CORE_ACTOR = "agentflow-core"

#: The only two edges the core actor may write, and nothing else.
CLOSE_EDGES = frozenset({("Review", "Done"), ("Review", "Superseded")})

# The merge-gate fragment: `merge-gate: pr=<n|none> head=<40 hex> merge=<40 hex>
# evidence=<path@stamp>`. It leads the note given to mark_done, and rides after
# a `note: ` once the service has prefixed its own boilerplate (`done: ... - note: `).
_MERGE_GATE_RE = re.compile(
    r"(?:^|\bnote: )merge-gate: pr=\S+ head=[0-9a-f]{40} merge=[0-9a-f]{40} evidence=\S")
_SUPERSEDE_COMMIT_RE = re.compile(r"superseded_by: commit:[0-9a-f]{4,40}\b")


def merge_gate_note_ok(note: str | None) -> bool:
    """Shape check only, like queue_block.evidenced_supersede - the evidence
    itself is core_close's to check before it calls, and the merged-evidence
    chain's to check after. True when the note carries the merge-gate
    fragment; a note that opens with `superseded_by:` must also name a
    `commit:<hex>` proof first."""
    text = " ".join((note or "").split())
    if text.startswith("superseded_by:") and not _SUPERSEDE_COMMIT_RE.match(text):
        return False
    return bool(_MERGE_GATE_RE.search(text))


def core_edge_ok(current: str | None, new: str, note: str | None) -> bool:
    """May the core actor write `current -> new` with this note? Review -> Done
    or Review -> Superseded only, each with a merge-gate note; Superseded also
    needs the `superseded_by: commit:` lead the supersede gate verifies."""
    if (current, new) not in CLOSE_EDGES or not merge_gate_note_ok(note):
        return False
    return new == "Done" or " ".join((note or "").split()).startswith("superseded_by: commit:")
