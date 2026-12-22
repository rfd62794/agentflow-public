"""`MemoryPort` over `agentflow_memory.store` (spec 6) - read-only by
contract: `recall` and `get` only, never `store_memory`, `append_memory` or
`forget_memory`. Swapping to the external RFD_Memory_MCP database or an HTTP
endpoint is a new adapter, not a builder change.

`store.recall` is async and returns ranked rows keyed by memory key; its
rows do not carry `scope`, so each hit is resolved through `get_memory` to
read the row's scope before the scope filter applies it."""

from __future__ import annotations

import asyncio

from . import scope as _scope
from .types import Item


class StoreMemoryPort:
    """The default adapter: the install's memory.db read through the store."""

    def __init__(self, db_path: str, *, store=None):
        from agentflow_memory import store as _store
        self._db = db_path
        self._store = store or _store

    def _to_item(self, row: dict, rank: float = 0.0) -> Item:
        return Item(id=str(row.get("key", "")),
                    kind=str(row.get("layer") or "memory"),
                    text=str(row.get("content") or ""),
                    source=str(row.get("source") or "memory"),
                    written_at=str(row.get("updated_at") or row.get("created_at") or ""),
                    scope=str(row.get("scope") or ""),
                    tag=str(row.get("layer") or ""),
                    rank=rank)

    def recall(self, query: str, scope_allow: frozenset, k: int) -> list[Item]:
        """Ranked hits, scope-filtered by the caller's allowed set, top `k`."""
        found = asyncio.run(self._store.recall(query, db_path=self._db,
                                               max_results=max(k * 4, 20)))
        out = []
        for pos, hit in enumerate(found.get("results") or []):
            key = hit.get("key")
            if not key:
                continue
            row = self._store.get_memory(key, db_path=self._db) or {}
            scope_name = _scope.normalize(
                str(row.get("scope") or hit.get("scope") or ""))
            if scope_name not in scope_allow:
                continue
            merged = dict(row) if row else dict(hit)
            merged["scope"] = scope_name
            out.append(self._to_item(merged, rank=float(k - pos)))
            if len(out) >= k:
                break
        return out

    def get(self, key: str) -> Item | None:
        row = self._store.get_memory(key, db_path=self._db)
        return self._to_item(row) if row else None
