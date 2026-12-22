"""Budget and truncation (spec 4.2/4.4): whole items are dropped, never cut
mid-item, in a fixed per-section order with ties on `id` so the result is
deterministic. Dropped ids come back as pointers the caller can fetch.

`drop_key` gives the section's drop order (first = dropped first); the
builder supplies it - snapshot drops the oldest event first, memory the
lowest rank. Rules and handoff never reach this function: rules overflow is
an error pack, handoff is only clipped per item. The estimate is
`context.estimate_tokens` (len/4) reused, not edited."""

from __future__ import annotations

from agentflow_loop.context import estimate_tokens


def truncate(items, tokens: int, *, drop_key=None) -> tuple[list, list[str]]:
    """`items` that fit inside `tokens` (estimated), plus the dropped ids in
    drop order. Kept items retain their incoming order."""
    items = list(items)
    if _cost(items) <= tokens:
        return items, []
    order = sorted(items, key=drop_key) if drop_key else sorted(items, key=lambda i: i.id)
    drop_ids = [item.id for item in order]
    kept = list(items)
    dropped: list[str] = []
    for item_id in drop_ids:
        if _cost(kept) <= tokens:
            break
        kept = [item for item in kept if item.id != item_id]
        dropped.append(item_id)
    return kept, dropped


def _cost(items) -> int:
    return sum(estimate_tokens(getattr(item, "text", "")) for item in items)
