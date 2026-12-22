"""The human-signal ledger — one row per human intervention, never its content.

The queue's status log already records that a write landed; this ledger
records what a human's write MEANT for the harness: a send-back says the
delegation, not the model, needs a harder gate; an accept says the lane can
loosen; a nudge says the work needed a steer the harness could have supplied.
Free-lane drafts join in through source_id so an edit lands on the exact
verdict it reworked (the exact-key rule in free_ramp_joiners). The row is
deliberately thin — actor, repo, file, kind, a numeric or short-enum detail,
an optional source pointer — because the moment draft or message text
enters an append-only ledger the privacy floor is gone; train the harness,
not the model, and train it on counts.

The row shape (stamp/actor/repo/file/kind/detail) mirrors delegate_audit's —
same ledger machinery, same "keep the detail short" rule.
"""
from __future__ import annotations

import difflib
from pathlib import Path

from agentflow_loop import ledgers

NAME = "human-signal"

KINDS = ("sendback", "accept", "nudge", "edit", "discard", "model_reset")


HUMAN, OVERSEER = "human", "overseer"


def is_human_row(row) -> bool:
    """True for a row a human wrote. A row with no actor_class is an old row,
    written when only humans reached this ledger - it stays human. Every
    training/label consumer (few-shot pool, shadow-replay candidates, the
    `done` event, the mail-draft joiner) filters on this; counts() does not:
    an overseer's write is still telemetry."""
    return str((row or {}).get("actor_class") or HUMAN) == HUMAN


def record(state_dir, kind, *, repo, file, actor, detail,
           source_kind=None, source_id=None, actor_class=None) -> dict | None:
    """Append one row; returns the stamped row or None when the write could
    not land (no state_dir, unknown ledger, I/O). Raises ValueError on a kind
    outside KINDS — every writer passes a literal, so a bad kind is a bug the
    caller must fix, not a signal worth dropping."""
    if kind not in KINDS:
        raise ValueError(f"human-signal kind must be one of {KINDS}, got {kind!r}")
    if isinstance(detail, str) and len(detail) > 40:
        raise ValueError("human-signal detail must be numeric or a short enum, "
                         "never draft/message/diff text")
    if not state_dir:
        return None
    row = {"actor": str(actor), "repo": str(repo), "file": str(file),
           "kind": kind, "detail": detail}
    if actor_class is not None:
        row["actor_class"] = str(actor_class)
    if source_kind is not None:
        row["source_kind"] = str(source_kind)
    if source_id is not None:
        row["source_id"] = str(source_id)
    return ledgers.append(Path(state_dir), NAME, row)


def queue_write(state_dir, *, repo, file, actor, old, new) -> dict | None:
    """The row for a human's queue status write, or None for an agent's.

    Review -> Done is `accept` (the work shipped as the harness produced it);
    Review -> anywhere else is `sendback` (a rejected verdict); every other
    write that is not one of the two human-only gates is a `nudge` —
    requeues, unblocks, reassigns, notes. Approve and non-Review -> Done are
    the gate edges themselves: a gate's own stamp is not an intervention
    signal, so they write nothing. detail carries the transition edge
    ("Review->Blocked"), a short enum, never the note. The row carries
    actor_class (human|overseer): an overseer's accept/sendback is a delegate's
    stamp, not Robert's verdict, so label consumers drop it (is_human_row)."""
    from directive_queue_mcp import queue_block
    if actor in queue_block.HUMAN_ACTORS:
        actor_class = HUMAN
    elif actor in queue_block.OVERSEER_ACTORS:
        actor_class = OVERSEER            # counted as signal, never a label
    else:
        return None
    old_s, new_s = str(old or ""), str(new or "")
    if new_s == "Done":
        kind = "accept" if old_s == "Review" else None
    elif old_s == "Review" and new_s != old_s:
        kind = "sendback"
    elif new_s == "Approved":
        kind = None
    else:
        kind = "nudge"
    if kind is None:
        return None
    return record(state_dir, kind, repo=repo, file=file, actor=actor,
                  detail=f"{old_s or 'none'}->{new_s}", actor_class=actor_class)


def mail_outcome(state_dir, *, repo, file, actor, source_id, sent,
                 drafted) -> dict | None:
    """The free-lane mail verdict as a signal row: `edit` when the sent body
    is a rework of the draft, `discard` when the draft went unused — the send
    never landed, or the body diverged past the same overlap note_sent calls
    "wrong". Sent-as-is writes nothing: a row names an intervention and there
    was none. detail is the 1-ratio distance, never either text."""
    if sent is None:
        return record(state_dir, "discard", repo=repo, file=file, actor=actor,
                      detail="unsent", source_kind="mail-draft",
                      source_id=source_id)
    sent_text, draft_text = str(sent), str(drafted or "")
    if sent_text.strip() == draft_text.strip():
        return None
    from agentflow_free import outcomes
    ratio = difflib.SequenceMatcher(None, draft_text, sent_text).ratio()
    kind = "edit" if ratio >= outcomes.PARTIAL_OVERLAP else "discard"
    return record(state_dir, kind, repo=repo, file=file, actor=actor,
                  detail=round(1.0 - ratio, 3), source_kind="mail-draft",
                  source_id=source_id)


def counts(state_dir, since) -> tuple[str, ...] | None:
    """The daily report's "Human signal (7d)" lines — kind totals, then repo
    totals — or None when there is no state_dir to read. `since` is the
    report's 7d date floor (an ISO date); a row whose ts predates it is out."""
    if not state_dir:
        return None
    try:
        rows, _bad = ledgers.read(Path(state_dir), NAME)
    except Exception:                                   # noqa: BLE001
        return None
    cutoff = str(since or "")
    kinds: dict[str, int] = {}
    repos: dict[str, int] = {}
    for row in rows:
        stamp = str(row.get("ts") or row.get("at") or "")
        if cutoff and stamp[:10] < cutoff:
            continue
        kinds[str(row.get("kind") or "?")] = kinds.get(str(row.get("kind") or "?"), 0) + 1
        repos[str(row.get("repo") or "?")] = repos.get(str(row.get("repo") or "?"), 0) + 1
    if not kinds:
        return ("none recorded",)
    return ("kinds: " + ", ".join(f"{k} {n}" for k, n in sorted(kinds.items())),
            "repos: " + ", ".join(f"{r} {n}" for r, n in sorted(repos.items())))
